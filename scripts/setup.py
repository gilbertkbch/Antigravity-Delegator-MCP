#!/usr/bin/env python3
"""Install and register the Antigravity-Delegator-MCP server.

This script uses only the Python standard library. The setup.ps1 and setup.sh
launchers locate a compatible Python interpreter before invoking it.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from datetime import datetime, timezone
from typing import Callable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_NAME = "antigravity-delegation-mcp"
PLUGIN_NAME = "antigravity-delegation-mcp"
SKILL_NAME = "antigravity-delegation-mcp"
RUNTIME_DIRNAME = "antigravity-delegation-mcp"
DEFAULT_SUPPORTED_OPENCODE_VERSION = "2.7.0"
SUPPORTED_OPENCODE_VERSION_KEY = "supported_opencode_version"
# Previous-version MCP server registration names. Kept so `--force` upgrades can
# remove stale entries and avoid duplicate registrations in mcp_config.json.
LEGACY_SERVER_NAMES = ("agy-opencode-delegation",)
ASSETS_DIR = REPO_ROOT / "src" / "agy_opencode_mcp" / "assets"
PLUGIN_SOURCE = ASSETS_DIR / "plugins" / PLUGIN_NAME
SKILL_SOURCE = ASSETS_DIR / "skills" / SKILL_NAME
DEFAULT_ENV = {
    "OPENCODE_PORT": "0",
    "OPENCODE_AUTO_SERVE": "true",
    "DELEGATION_MAX_OUTPUT_CHARS": "10000",
    "DELEGATION_WALL_CLOCK_S": "1200",
}
DEFAULT_TIMEOUT_SECONDS = 3600
IGNORE_ENTRIES = (
    ".agents/opencode/",
    ".agents/discovery/",
)
IGNORE_MARKER = "# OpenCode delegation MCP"


class SetupError(RuntimeError):
    """An actionable setup failure."""


def _platform(system: str | None = None) -> str:
    return (system or sys.platform).lower()


def venv_python_path(venv: Path, system: str | None = None) -> Path:
    if _platform(system).startswith("win"):
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def entrypoint_path(venv: Path, system: str | None = None) -> Path:
    if _platform(system).startswith("win"):
        return venv / "Scripts" / "agy-opencode-mcp.exe"
    return venv / "bin" / "agy-opencode-mcp"


def _backup_path(path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = path.with_name(f"{path.name}.backup-{stamp}")
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.backup-{stamp}-{counter}")
        counter += 1
    return candidate


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _validate_timeout_seconds(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or (value != -1 and value < 1):
        raise SetupError("--timeout-seconds must be a positive integer (seconds) or -1 for no timeout.")
    return value


def _parse_timeout_seconds(raw: str) -> int:
    try:
        parsed = int(raw.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "--timeout-seconds must be a positive integer (seconds) or -1 for no timeout"
        ) from exc
    if parsed != -1 and parsed < 1:
        raise argparse.ArgumentTypeError(
            "--timeout-seconds must be a positive integer (seconds) or -1 for no timeout"
        )
    return parsed


_OPENCODE_VERSION_RE = re.compile(
    r"[vV]?(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)"
)
_SEMVER_RE = re.compile(
    r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?"
)


def get_supported_opencode_version(pyproject_path: Path | None = None) -> str:
    """Read the supported OpenCode version from ``pyproject.toml``.

    Uses ``[tool.agy_opencode_mcp].supported_opencode_version`` and removes
    any leading ``v``/``V`` prefix. Falls back to the v2.7.0 default when the
    file or setting is missing or unreadable.
    """
    path = (
        Path(pyproject_path)
        if pyproject_path is not None
        else REPO_ROOT / "pyproject.toml"
    )
    if path.is_dir():
        path = path / "pyproject.toml"
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except Exception:
        return DEFAULT_SUPPORTED_OPENCODE_VERSION
    tool = data.get("tool")
    if not isinstance(tool, dict):
        return DEFAULT_SUPPORTED_OPENCODE_VERSION
    config = tool.get("agy_opencode_mcp")
    if not isinstance(config, dict):
        return DEFAULT_SUPPORTED_OPENCODE_VERSION
    raw = config.get(SUPPORTED_OPENCODE_VERSION_KEY)
    if isinstance(raw, str):
        normalized = raw.strip().lstrip("vV")
        if normalized:
            return normalized
    return DEFAULT_SUPPORTED_OPENCODE_VERSION


def _normalize_version(version: str | None) -> str:
    if version is None:
        return ""
    return str(version).strip().lstrip("vV")


def _version_sort_key(version: str | None) -> tuple[object, ...] | None:
    text = _normalize_version(version)
    if not text:
        return None
    match = _SEMVER_RE.fullmatch(text)
    if match is None:
        return None
    major, minor, patch = (int(match.group(index)) for index in (1, 2, 3))
    prerelease = match.group(4)
    if prerelease is None:
        return (major, minor, patch, 1, ())
    identifiers: list[tuple[int, object]] = []
    for part in prerelease.split("."):
        if not part:
            return None
        if part.isdigit():
            identifiers.append((0, int(part)))
        else:
            identifiers.append((1, part))
    return (major, minor, patch, 0, tuple(identifiers))


def _parse_detected_version(output: str) -> str | None:
    match = _OPENCODE_VERSION_RE.search(output or "")
    if match is None:
        return None
    version = match.group(1)
    if _version_sort_key(version) is None:
        return None
    return version


def _stdin_is_interactive() -> bool:
    stdin = getattr(sys, "stdin", None)
    if stdin is None:
        return False
    try:
        return bool(stdin.isatty())
    except Exception:
        return False


def _ask_permission(
    prompt_fn: Callable[[str], bool] | None, message: str
) -> bool:
    if prompt_fn is not None:
        try:
            return bool(prompt_fn(message))
        except Exception:
            return False
    if not _stdin_is_interactive():
        return False
    try:
        answer = input(f"{message} [y/N] ")
    except (EOFError, KeyboardInterrupt, OSError):
        return False
    return answer.strip().lower() in {"y", "yes"}


def _invoke_runner(
    run_fn: Callable[..., object] | None, command: Sequence[str]
) -> object:
    argv = list(command)
    if run_fn is not None:
        return run_fn(argv, shell=False, check=False, capture_output=True, text=True)
    return subprocess.run(
        argv,
        shell=False,
        check=False,
        capture_output=True,
        text=True,
        timeout=300,
    )


def _runner_returncode(result: object) -> int:
    if result is None:
        return 1
    return int(getattr(result, "returncode", 0))


def _runner_text(result: object, attribute: str) -> str:
    value = getattr(result, attribute, "") or ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b[@-Z\\-_]"
)
_SPINNER_FRAME_RE = re.compile(
    r"^[•·oO0*\-]\s*"
    r"(?:upgrading|downloading|installing|fetching|resolving|loading|working|starting|checking)\b",
    re.IGNORECASE,
)


def _strip_ansi(text: object) -> str:
    """Remove ANSI CSI/OSC escape sequences and stray ESC control bytes."""
    if not text:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    cleaned = _ANSI_ESCAPE_RE.sub("", str(text))
    return cleaned.replace("\x1b", "")


def _is_spinner_only(text: str) -> bool:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return bool(lines) and all(_SPINNER_FRAME_RE.match(line) for line in lines)


def _sanitize_failure_output(text: object, limit: int = 600) -> str:
    """Strip ANSI/spinner noise, collapse redraw frames, and keep the output tail."""
    if not text:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    cleaned = _strip_ansi(str(text))
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n").replace("\x08", "")
    lines: list[tuple[str, bool]] = []
    for raw_line in cleaned.split("\n"):
        line = raw_line.strip()
        if not line or (lines and lines[-1][0] == line):
            continue
        lines.append((line, bool(_SPINNER_FRAME_RE.match(line))))
    meaningful = [line for line, is_spinner in lines if not is_spinner]
    if meaningful:
        result = "\n".join(meaningful)
    else:
        result = lines[-1][0] if lines else ""
    if limit > 0 and len(result) > limit:
        return "…" + result[-limit:]
    return result


def _runner_failure_detail(result: object, limit: int = 600) -> str:
    stderr = _sanitize_failure_output(_runner_text(result, "stderr"), limit=limit)
    stdout = _sanitize_failure_output(_runner_text(result, "stdout"), limit=limit)
    if stderr and not _is_spinner_only(stderr):
        return stderr
    if stdout and not _is_spinner_only(stdout):
        return stdout
    return stderr or stdout


def _ensure_repo_src_on_path() -> None:
    src_dir = str(REPO_ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)


def default_settings_file() -> Path:
    return Path.home() / ".gemini" / "config" / "antigravity-delegation-mcp-settings.json"


def default_managed_opencode_dir() -> Path:
    return Path.home() / ".gemini" / "runtime" / PLUGIN_NAME / "opencode"


def default_managed_venv_dir() -> Path:
    raw = os.environ.get("DELEGATION_RUNTIME_VENV_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".gemini" / "runtime" / RUNTIME_DIRNAME / "venv"


def default_log_dir() -> Path:
    raw = os.environ.get("DELEGATION_LOG_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".gemini" / "runtime" / RUNTIME_DIRNAME / "logs"


def _persist_opencode_location(
    settings_file: Path,
    *,
    binary_path: str,
    managed: bool,
    version: str | None,
) -> None:
    """Persist detected/installed OpenCode path in the settings file without losing model prefs."""
    _ensure_repo_src_on_path()
    from agy_opencode_mcp.settings import save_opencode_location

    save_opencode_location(
        binary_path,
        managed=managed,
        version=version,
        settings_file=settings_file,
    )


def _detect_existing_opencode_for_setup(
    *,
    opencode_bin: str | None,
    settings_file: Path,
    managed_opencode_dir: Path,
) -> tuple[str, bool] | None:
    """Detect any already-installed OpenCode binary (explicit, stored, managed, or PATH)."""
    _ensure_repo_src_on_path()
    from agy_opencode_mcp.harness.runtime import (
        detect_existing_opencode,
        is_path_inside_managed_dir,
    )

    if opencode_bin is not None:
        cleaned = str(opencode_bin).strip()
        if not cleaned:
            return None
        return cleaned, is_path_inside_managed_dir(cleaned, managed_opencode_dir)

    return detect_existing_opencode(
        configured=None,
        settings_file=settings_file,
        managed_dir=managed_opencode_dir,
    )


def ensure_opencode(
    *,
    supported_version: str | None = None,
    install_prerequisites: bool = False,
    yes: bool = False,
    dry_run: bool = False,
    skip: bool = False,
    opencode_bin: str | None = None,
    npm_bin: str | None = None,
    prompt_fn: Callable[[str], bool] | None = None,
    run_fn: Callable[..., object] | None = None,
    managed_opencode_dir: Path | None = None,
    settings_file: Path | None = None,
    install_managed_fn: Callable[..., object] | None = None,
    patcher_fn: Callable[..., object] | None = None,
) -> str:
    """Detect existing OpenCode, install managed binary ONLY if missing, store location,
    and run the patcher check/upgrade on first installation.

    Never raises for a missing binary, network failure, detection failure, or declined
    permission; returns an actionable warning/status message instead.
    """
    del install_prerequisites, npm_bin  # Managed pure-Python installer needs no npm/prereq flag.
    if skip:
        return "Skipped OpenCode CLI check/install/upgrade (--skip-opencode)."

    supported = _normalize_version(supported_version)
    if not supported:
        supported = get_supported_opencode_version()
    if _version_sort_key(supported) is None:
        supported = DEFAULT_SUPPORTED_OPENCODE_VERSION
    target_label = f"v{supported}"

    resolved_managed_dir = (
        Path(managed_opencode_dir).expanduser()
        if managed_opencode_dir is not None
        else default_managed_opencode_dir()
    )
    resolved_settings_file = (
        Path(settings_file).expanduser()
        if settings_file is not None
        else default_settings_file()
    )
    manual_upgrade = f"opencode upgrade {supported}"

    detected_info = _detect_existing_opencode_for_setup(
        opencode_bin=opencode_bin,
        settings_file=resolved_settings_file,
        managed_opencode_dir=resolved_managed_dir,
    )

    # Case A: No OpenCode detected anywhere on the computer -> install managed binary
    # ONLY for the latest supported version into ~/.gemini/runtime/antigravity-delegation-mcp/opencode/
    if detected_info is None:
        if dry_run:
            return (
                f"No OpenCode CLI detected. Would install managed OpenCode {target_label} "
                f"into {resolved_managed_dir}."
            )
        _ensure_repo_src_on_path()
        from agy_opencode_mcp.harness.runtime import install_managed_opencode

        installer = install_managed_fn or install_managed_opencode
        try:
            runtime_info = installer(
                version=supported,
                install_dir=resolved_managed_dir,
            )
        except Exception as exc:
            return (
                f"Warning: Managed OpenCode {target_label} installation into "
                f"{resolved_managed_dir} failed: {exc}. You can retry setup later or "
                f"install OpenCode {target_label} manually."
            )
        binary_path = str(getattr(runtime_info, "binary_path", runtime_info))
        installed_ver = getattr(runtime_info, "version", supported) or supported
        try:
            _persist_opencode_location(
                resolved_settings_file,
                binary_path=binary_path,
                managed=True,
                version=str(installed_ver),
            )
        except Exception:
            pass
        return (
            f"Installed managed OpenCode CLI v{installed_ver} into {resolved_managed_dir} "
            f"(stored location in {resolved_settings_file})."
        )

    # Case B: OpenCode is ALREADY installed -> DO NOT install a duplicate copy.
    # Store its location for the patcher and run the patcher check on first install.
    resolved_opencode, is_managed = detected_info

    def _detection_error() -> str:
        return (
            "Warning: there was an error detecting the OpenCode version; reinstall "
            f"OpenCode {target_label} (for example: {manual_upgrade})."
        )

    if not dry_run:
        try:
            _persist_opencode_location(
                resolved_settings_file,
                binary_path=resolved_opencode,
                managed=is_managed,
                version=None,
            )
        except Exception:
            pass

    if patcher_fn is not None:
        return str(
            patcher_fn(
                opencode_bin=resolved_opencode,
                supported_version=supported,
                is_managed=is_managed,
                yes=yes,
                dry_run=dry_run,
            )
        )

    try:
        result = _invoke_runner(run_fn, [resolved_opencode, "--version"])
    except Exception:
        return _detection_error()
    if _runner_returncode(result) != 0:
        return _detection_error()
    version_output = (
        _runner_text(result, "stdout").strip()
        or _runner_text(result, "stderr").strip()
    )
    detected = _parse_detected_version(version_output)
    if detected is None:
        return _detection_error()

    if not dry_run:
        try:
            _persist_opencode_location(
                resolved_settings_file,
                binary_path=resolved_opencode,
                managed=is_managed,
                version=detected,
            )
        except Exception:
            pass

    detected_key = _version_sort_key(detected)
    supported_key = _version_sort_key(supported)
    if detected_key is None or supported_key is None:
        return _detection_error()
    if not detected_key < supported_key:
        return (
            f"OpenCode v{detected} at {resolved_opencode} meets the supported version "
            f"{target_label}; no action needed (patcher check: up to date; location stored)."
        )

    upgrade_cmd = [resolved_opencode, "upgrade", supported]
    if dry_run:
        return (
            f"Patcher check: OpenCode v{detected} is unsupported (older than {target_label}). "
            f"Would upgrade OpenCode from v{detected} to {target_label}: {manual_upgrade}"
        )
    if not yes:
        prompt = (
            f"Patcher check: OpenCode v{detected} is unsupported; the supported version is "
            f"{target_label}. Upgrade now?"
        )
        if not _ask_permission(prompt_fn, prompt):
            return (
                f"Warning: OpenCode v{detected} is unsupported (supported version: "
                f"{target_label}). Upgrade manually with: {manual_upgrade} "
                f"(or run patch.ps1 / patch.sh)."
            )

    if is_managed and run_fn is None:
        _ensure_repo_src_on_path()
        from agy_opencode_mcp.harness.runtime import install_managed_opencode

        installer = install_managed_fn or install_managed_opencode
        try:
            runtime_info = installer(
                version=supported,
                install_dir=resolved_managed_dir,
            )
            new_path = str(getattr(runtime_info, "binary_path", resolved_opencode))
            _persist_opencode_location(
                resolved_settings_file,
                binary_path=new_path,
                managed=True,
                version=supported,
            )
            return f"Upgraded managed OpenCode from v{detected} to {target_label}."
        except Exception as exc:
            return (
                f"Warning: Managed OpenCode upgrade to {target_label} failed: {exc}. "
                f"Run patch.ps1 / patch.sh to retry."
            )

    try:
        result = _invoke_runner(run_fn, upgrade_cmd)
    except Exception as exc:
        return (
            f"Warning: OpenCode upgrade to {target_label} failed: {exc}. Upgrade "
            f"manually with: {manual_upgrade}"
        )
    if _runner_returncode(result) != 0:
        detail = _runner_failure_detail(result)
        suffix = f": {detail}" if detail else ""
        return (
            f"Warning: OpenCode upgrade to {target_label} failed{suffix}. Upgrade "
            f"manually with: {manual_upgrade}"
        )
    try:
        _persist_opencode_location(
            resolved_settings_file,
            binary_path=resolved_opencode,
            managed=is_managed,
            version=supported,
        )
    except Exception:
        pass
    return f"Upgraded OpenCode from v{detected} to {target_label}."


def install_mcp_config(
    config_path: Path,
    executable: Path,
    *,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    force: bool = False,
    dry_run: bool = False,
) -> str:
    """Merge the MCP server entry without disturbing other configured servers."""
    effective_timeout = _validate_timeout_seconds(timeout_seconds)
    config: dict[str, object] = {}
    if config_path.exists():
        try:
            raw_text = config_path.read_text(encoding="utf-8-sig")
            if raw_text.strip():
                loaded = json.loads(raw_text)
            else:
                loaded = {}
        except (OSError, json.JSONDecodeError) as exc:
            raise SetupError(f"Cannot read valid JSON from {config_path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise SetupError(f"MCP configuration must be a JSON object: {config_path}")
        config = loaded

    servers = config.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise SetupError(f"mcpServers must be a JSON object: {config_path}")

    entry = {
        "command": str(executable.resolve()),
        "args": [],
        "env": dict(DEFAULT_ENV),
        "timeoutSeconds": effective_timeout,
    }
    existing = servers.get(SERVER_NAME)
    stale_legacy = [name for name in LEGACY_SERVER_NAMES if name in servers]
    if existing == entry and not (force and stale_legacy):
        return f"MCP registration is already current: {config_path}"
    if existing is not None and not force:
        raise SetupError(
            f"MCP server {SERVER_NAME!r} already exists in {config_path}. "
            "Use --force to back it up and replace it."
        )

    action = "update" if existing is not None else "add"
    if dry_run:
        if force and stale_legacy:
            return (
                f"Would {action} MCP registration and remove legacy server entries: "
                f"{config_path}"
            )
        return f"Would {action} MCP registration: {config_path}"

    if config_path.exists():
        backup = _backup_path(config_path)
        config_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(config_path, backup)
        print(f"Backed up MCP configuration: {backup}")

    if force:
        # Remove stale previous-version registrations after backup so v0.4.x upgrades
        # do not leave duplicate MCP server entries in mcp_config.json.
        for legacy_name in LEGACY_SERVER_NAMES:
            servers.pop(legacy_name, None)
    servers[SERVER_NAME] = entry
    config["mcpServers"] = servers
    _atomic_write(config_path, json.dumps(config, indent=2, ensure_ascii=False) + "\n")
    return f"Registered MCP server: {config_path}"


def _rename_with_retry(
    src: Path,
    dst: Path,
    *,
    delays: tuple[float, ...] = (0.05, 0.1, 0.2, 0.4),
) -> None:
    """Rename a path, retrying transient PermissionError locks (e.g. Windows watchers)."""
    for delay in delays:
        try:
            src.rename(dst)
            return
        except PermissionError:
            time.sleep(delay)
    src.rename(dst)


def _tree_files(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _install_directory(
    source: Path,
    destination: Path,
    *,
    label: str,
    noun: str,
    required: Sequence[Path],
    force: bool = False,
    dry_run: bool = False,
) -> str:
    """Install a directory tree through a staging directory and retain any backup."""
    title = label[0].upper() + label[1:]
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise SetupError(f"{title} is incomplete; missing: {', '.join(missing)}")

    if destination.is_symlink():
        raise SetupError(f"Refusing to replace a symlinked {noun} directory: {destination}")
    if destination.exists():
        if not destination.is_dir():
            raise SetupError(f"{title} destination is not a directory: {destination}")
        if _tree_files(source) == _tree_files(destination):
            return f"{title} is already current: {destination}"
        if not force:
            raise SetupError(
                f"{title} already exists with different content: {destination}. "
                "Use --force to back it up and replace it."
            )

    if dry_run:
        return f"Would install {label}: {destination}"

    destination.parent.mkdir(parents=True, exist_ok=True)
    staging_parent = Path(
        tempfile.mkdtemp(prefix=f".{PLUGIN_NAME}-", dir=str(destination.parent))
    )
    staging = staging_parent / destination.name
    backup: Path | None = None
    try:
        shutil.copytree(source, staging)
        if destination.exists():
            backup = _backup_path(destination)
            try:
                _rename_with_retry(destination, backup)
            except PermissionError as exc:
                raise SetupError(
                    f"Could not back up existing {noun} directory {destination} "
                    f"(access denied; close any program using it and retry): {exc}"
                ) from exc
        try:
            _rename_with_retry(staging, destination)
        except PermissionError:
            try:
                shutil.copytree(staging, destination)
            except Exception:
                shutil.rmtree(destination, ignore_errors=True)
                raise
    except Exception:
        if backup is not None and backup.exists() and not destination.exists():
            _rename_with_retry(backup, destination)
        raise
    finally:
        shutil.rmtree(staging_parent, ignore_errors=True)

    if backup is not None:
        print(f"Backed up {label}: {backup}")
    return f"Installed {label}: {destination}"


def install_plugin(
    source: Path,
    destination: Path,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> str:
    """Install the companion plugin through a staging directory and retain any backup."""
    return _install_directory(
        source,
        destination,
        label="companion plugin",
        noun="plugin",
        required=(
            source / "plugin.json",
            source / "rules" / "AGENTS.md",
            source / "skills" / "opencode-delegator-off" / "SKILL.md",
            source / "skills" / "opencode-models" / "SKILL.md",
            source / "skills" / "opencode-delegation-rules" / "SKILL.md",
            source / "agents" / "opencode-worker.md",
        ),
        force=force,
        dry_run=dry_run,
    )


def install_skill(
    source: Path,
    destination: Path,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> str:
    """Install the standalone skill through a staging directory."""
    return _install_directory(
        source,
        destination,
        label="standalone skill",
        noun="skill",
        required=(source / "SKILL.md",),
        force=force,
        dry_run=dry_run,
    )


def _git_root(target: Path) -> Path:
    if not target.is_dir():
        raise SetupError(f"Target repository directory does not exist: {target}")
    result = subprocess.run(
        ["git", "-C", str(target), "rev-parse", "--show-toplevel"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "not a Git work tree"
        raise SetupError(f"Invalid target repository {target}: {detail}")
    return Path(result.stdout.strip()).resolve()


def update_target_gitignore(target: Path, *, dry_run: bool = False) -> str:
    """Append missing audit entries to an explicitly selected Git work tree."""
    root = _git_root(target.expanduser().resolve())
    ignore_path = root / ".gitignore"
    content = ignore_path.read_text(encoding="utf-8") if ignore_path.exists() else ""
    lines = {line.strip() for line in content.splitlines()}
    missing = [entry for entry in IGNORE_ENTRIES if entry not in lines]
    if not missing:
        return f"Target .gitignore is already current: {ignore_path}"
    if dry_run:
        return f"Would update target .gitignore: {ignore_path}"

    newline = "\r\n" if "\r\n" in content else "\n"
    updated = content
    if updated and not updated.endswith(("\n", "\r")):
        updated += newline
    if IGNORE_MARKER not in lines:
        updated += IGNORE_MARKER + newline
    updated += newline.join(missing) + newline
    _atomic_write(ignore_path, updated)
    return f"Updated target .gitignore: {ignore_path}"


def _run(command: Sequence[str]) -> None:
    try:
        subprocess.run(list(command), check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SetupError(f"Command failed: {' '.join(command)}: {exc}") from exc


def ensure_git(*, install_prerequisites: bool, dry_run: bool) -> None:
    if shutil.which("git"):
        return

    if not install_prerequisites:
        raise SetupError(
            "Git is not available on PATH. Install Git, or rerun the platform "
            "launcher with --install-prerequisites."
        )

    if _platform().startswith("win"):
        if not shutil.which("winget"):
            raise SetupError("Git is missing and winget is unavailable. Install Git manually.")
        command = [
            "winget", "install", "--exact", "--id", "Git.Git", "--silent",
            "--accept-package-agreements", "--accept-source-agreements",
        ]
    elif sys.platform == "darwin":
        if not shutil.which("brew"):
            raise SetupError("Git is missing and Homebrew is unavailable. Install Git manually.")
        command = ["brew", "install", "git"]
    else:
        raise SetupError("Automatic Git installation is supported only on Windows and macOS.")

    if dry_run:
        print(f"Would install Git: {' '.join(command)}")
        return
    _run(command)
    if not shutil.which("git"):
        raise SetupError("Git was installed but is not on PATH. Restart the terminal and rerun setup.")


def _venv_is_compatible(python: Path) -> bool:
    if not python.is_file():
        return False
    result = subprocess.run(
        [str(python), "-c", "import sys; print(sys.version_info >= (3, 11))"],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == "True"


def prepare_venv(
    *,
    dev: bool = False,
    recreate: bool = False,
    dry_run: bool = False,
    editable: bool = False,
    venv_dir: Path | None = None,
) -> Path:
    use_editable = bool(editable or dev)
    if venv_dir is not None:
        venv = Path(venv_dir).expanduser()
    elif use_editable:
        # Preserve the repo-local editable development workflow for --editable/--dev.
        venv = REPO_ROOT / ".venv"
    else:
        # Default installations live in a non-editable managed runtime venv that
        # survives repo moves/updates and does not depend on a Git checkout.
        venv = default_managed_venv_dir()
    python = venv_python_path(venv)
    executable = entrypoint_path(venv)

    if venv.exists() and not venv.is_dir():
        raise SetupError(f"Virtual environment path is not a directory: {venv}")
    if venv.exists() and recreate:
        if dry_run:
            print(f"Would recreate virtual environment: {venv}")
        else:
            shutil.rmtree(venv)
    elif venv.exists() and not _venv_is_compatible(python):
        raise SetupError(
            f"Existing virtual environment is missing or uses Python < 3.11: {venv}. "
            "Use --recreate-venv to replace it."
        )

    if dry_run:
        mode = "editable mode" if use_editable else "non-editable (managed runtime) mode"
        print(f"Would create or reuse virtual environment: {venv}")
        print(f"Would install {REPO_ROOT} in {mode} (dev={dev})")
        return executable

    if not python.exists():
        venv.parent.mkdir(parents=True, exist_ok=True)
        _run([sys.executable, "-m", "venv", str(venv)])
    requirement = f"{REPO_ROOT}[dev]" if dev else str(REPO_ROOT)
    if use_editable:
        _run([str(python), "-m", "pip", "install", "-e", requirement])
    else:
        _run([str(python), "-m", "pip", "install", requirement])
    _run([str(python), "-c", "import agy_opencode_mcp"])
    if not executable.is_file():
        raise SetupError(f"Package installation did not create the expected entrypoint: {executable}")
    print(f"Installed package and virtual environment: {venv}")
    return executable


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--editable",
        action="store_true",
        help="Install into the repository .venv in editable mode (development)",
    )
    parser.add_argument(
        "--dev",
        action="store_true",
        help="Install into the repository .venv in editable mode with development dependencies",
    )
    parser.add_argument(
        "--target-repo",
        action="append",
        default=[],
        type=Path,
        help="Add recommended .gitignore entries to this Git work tree; repeatable",
    )
    parser.add_argument("--dry-run", action="store_true", help="Show changes without writing files")
    parser.add_argument(
        "--force", action="store_true", help="Back up and replace an existing server/plugin installation"
    )
    parser.add_argument(
        "--install-prerequisites",
        action="store_true",
        help="Allow installation of missing Git; launchers also handle missing Python",
    )
    parser.add_argument(
        "--recreate-venv",
        action="store_true",
        help="Explicitly replace the existing virtual environment (managed or repository .venv)",
    )
    parser.add_argument(
        "--skip-opencode",
        action="store_true",
        help="Skip checking, installing, or upgrading the OpenCode CLI",
    )
    parser.add_argument(
        "--skip-model-setup",
        action="store_true",
        help="Skip interactive default & fallback model configuration",
    )
    parser.add_argument(
        "--model-ui",
        choices=("auto", "window", "cli"),
        default="auto",
        help="UI mode for interactive model setup (default: auto)",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Approve OpenCode CLI installation/upgrade without prompting",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=_parse_timeout_seconds,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=(
            "Antigravity MCP tool-call timeoutSeconds in mcp_config.json "
            f"('-1' for no timeout; default: {DEFAULT_TIMEOUT_SECONDS})"
        ),
    )
    parser.add_argument("--config-path", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--plugin-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--skill-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--settings-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--managed-opencode-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--venv-dir",
        type=Path,
        help="Override target virtual environment directory",
    )
    return parser


def configure_models(
    settings_file: Path,
    *,
    yes: bool = False,
    dry_run: bool = False,
    skip: bool = False,
    ui: str = "auto",
    managed_opencode_dir: Path | None = None,
    input_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], None] | None = None,
) -> str:
    """Run the smooth default + 1-3 fallback model setup workflow during installation."""
    if skip:
        return "Skipped model setup (--skip-model-setup)."
    if dry_run:
        return (
            f"Would configure default and 0-3 optional fallback models in {settings_file} "
            "(customize anytime via /opencode-models or `agy-opencode config setup`)."
        )
    if yes:
        return (
            "Kept default/configured model settings (--yes). "
            "Customize anytime via /opencode-models or `agy-opencode config setup`."
        )
    if input_fn is None and not sys.stdin.isatty():
        return (
            "Skipped interactive model setup (non-interactive terminal). "
            "Customize anytime via /opencode-models or `agy-opencode config setup`."
        )

    src_dir = REPO_ROOT / "src"
    if src_dir.is_dir() and str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    from agy_opencode_mcp.model_setup import run_model_setup_wizard

    ui_mode = ui if ui in {"auto", "window", "cli"} else "auto"
    result = run_model_setup_wizard(
        settings_file,
        ui=ui_mode,  # type: ignore[arg-type]
        managed_dir=managed_opencode_dir,
        input_fn=input_fn,
        output_fn=output_fn,
    )
    return result.message


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if sys.version_info < (3, 11):
        print("error: Python 3.11 or newer is required.", file=sys.stderr)
        return 1

    try:
        ensure_git(
            install_prerequisites=args.install_prerequisites,
            dry_run=args.dry_run,
        )
        executable = prepare_venv(
            dev=args.dev,
            recreate=args.recreate_venv,
            dry_run=args.dry_run,
            editable=args.editable,
            venv_dir=args.venv_dir,
        )
        settings_file = (
            args.settings_file
            or default_settings_file()
        ).expanduser()
        managed_opencode_dir = (
            args.managed_opencode_dir
            or default_managed_opencode_dir()
        ).expanduser()
        print(
            ensure_opencode(
                install_prerequisites=args.install_prerequisites,
                yes=args.yes,
                dry_run=args.dry_run,
                skip=args.skip_opencode,
                managed_opencode_dir=managed_opencode_dir,
                settings_file=settings_file,
            )
        )
        print(
            configure_models(
                settings_file,
                yes=args.yes,
                dry_run=args.dry_run,
                skip=args.skip_model_setup,
                ui=args.model_ui,
                managed_opencode_dir=managed_opencode_dir,
            )
        )
        config_path = (
            args.config_path
            or Path.home() / ".gemini" / "config" / "mcp_config.json"
        ).expanduser()
        plugin_dir = (
            args.plugin_dir
            or Path.home() / ".gemini" / "config" / "plugins" / PLUGIN_NAME
        ).expanduser()
        skill_dir = (
            args.skill_dir
            or Path.home() / ".gemini" / "config" / "skills" / SKILL_NAME
        ).expanduser()
        print(
            install_mcp_config(
                config_path,
                executable,
                timeout_seconds=args.timeout_seconds,
                force=args.force,
                dry_run=args.dry_run,
            )
        )
        print(
            install_plugin(
                PLUGIN_SOURCE,
                plugin_dir,
                force=args.force,
                dry_run=args.dry_run,
            )
        )
        print(
            install_skill(
                SKILL_SOURCE,
                skill_dir,
                force=args.force,
                dry_run=args.dry_run,
            )
        )
        for target in args.target_repo:
            print(update_target_gitignore(target, dry_run=args.dry_run))
    except SetupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print("\nDry run complete; no setup files were changed." if args.dry_run else "\nSetup complete.")
    print(f"MCP entrypoint: {executable}")
    print(f"MCP configuration: {config_path}")
    print(f"MCP timeoutSeconds: {args.timeout_seconds}")
    print(f"Companion plugin: {plugin_dir}")
    print(f"Standalone skill: {skill_dir}")
    if not args.dry_run:
        print("Restart Antigravity to load the MCP server, companion plugin, and standalone skill.")
    print(
        f"Supported OpenCode version: v{get_supported_opencode_version()}. "
        "Use /opencode-models or `agy-opencode config setup` (or `patch --configure-models`) "
        "to customize your default model and 0-3 optional automatic fallback alternatives. "
        "If an API key needs to be added, do so in OpenCode using the `opencode` command (e.g. `opencode auth login`)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
