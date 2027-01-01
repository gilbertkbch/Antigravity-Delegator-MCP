"""Wheel-safe installer and uninstaller for Antigravity-Delegator-MCP.

This module is self-contained inside the installed ``agy_opencode_mcp`` package:
all companion plugin and standalone skill files are read from package assets
(``agy_opencode_mcp/assets/...``) so it works from a wheel with no dependency on
``scripts/setup.py``, ``scripts/uninstall.py``, or a Git checkout.

It is exposed through both CLI entrypoints:

* ``agy-opencode setup`` / ``agy-opencode uninstall``
* ``agy-opencode-mcp setup`` / ``agy-opencode-mcp uninstall``
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.metadata
import importlib.resources
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.parse
import urllib.request
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

PROJECT_NAME = "agy-opencode-delegation-mcp"
PACKAGE_NAME = "agy_opencode_mcp"
SERVER_NAME = "antigravity-delegation-mcp"
PLUGIN_NAME = "antigravity-delegation-mcp"
SKILL_NAME = "antigravity-delegation-mcp"
RUNTIME_DIRNAME = "antigravity-delegation-mcp"
DEFAULT_SUPPORTED_OPENCODE_VERSION = "2.7.0"
SUPPORTED_OPENCODE_VERSION_KEY = "supported_opencode_version"
# Previous-version MCP server registration names. Kept so `--force` upgrades can
# remove stale entries and avoid duplicate registrations in mcp_config.json.
LEGACY_SERVER_NAMES = ("agy-opencode-delegation",)
# Previous-version plugin/skill/runtime folders (preserved to clean old installs).
LEGACY_PLUGIN_NAMES = ("opencode-delegation",)
LEGACY_SKILL_NAMES = ("opencode-delegation",)
LEGACY_RUNTIME_DIRNAMES = ("agy-opencode",)
POLICY_RULE_FILENAME = "antigravity-delegation-policy.md"
MANAGED_RULE_MCP_NAMES = (SERVER_NAME, *LEGACY_SERVER_NAMES)
_RULE_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)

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

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
PLUGIN_SOURCE = ASSETS_DIR / "plugins" / PLUGIN_NAME
SKILL_SOURCE = ASSETS_DIR / "skills" / SKILL_NAME


@contextlib.contextmanager
def bundled_plugin_source() -> Iterator[Path]:
    """Yield a concrete path to the bundled companion plugin directory."""
    resource = importlib.resources.files(PACKAGE_NAME).joinpath(
        "assets", "plugins", PLUGIN_NAME
    )
    if resource.is_dir():
        with importlib.resources.as_file(resource) as resolved:
            yield resolved
            return
    fallback = Path(__file__).resolve().parents[2] / "plugins" / PLUGIN_NAME
    if fallback.is_dir():
        yield fallback
        return
    raise SetupError(
        f"Bundled companion plugin assets not found (expected {PLUGIN_SOURCE})."
    )


@contextlib.contextmanager
def bundled_skill_source() -> Iterator[Path]:
    """Yield a concrete path to the bundled standalone skill directory."""
    resource = importlib.resources.files(PACKAGE_NAME).joinpath(
        "assets", "skills", SKILL_NAME
    )
    if resource.is_dir():
        with importlib.resources.as_file(resource) as resolved:
            yield resolved
            return
    fallback = Path(__file__).resolve().parents[2] / "skills" / SKILL_NAME
    if fallback.is_dir():
        yield fallback
        return
    raise SetupError(
        f"Bundled standalone skill assets not found (expected {SKILL_SOURCE})."
    )


def resolve_current_entrypoint() -> Path:
    """Resolve the active environment's ``agy-opencode-mcp`` executable."""
    name = "agy-opencode-mcp.exe" if _platform().startswith("win") else "agy-opencode-mcp"
    candidate = Path(sys.executable).parent / name
    if candidate.is_file():
        return candidate
    found = shutil.which("agy-opencode-mcp")
    if found:
        return Path(found)
    raise SetupError(
        f"Could not locate `{name}` next to {sys.executable} or on PATH. "
        "Reinstall `agy-opencode-delegation-mcp` and retry."
    )


def _is_current_python_in_venv(venv_dir: Path) -> bool:
    """Return True if the currently executing interpreter lives inside ``venv_dir``."""
    try:
        resolved_venv = Path(venv_dir).expanduser().resolve()
    except OSError:
        resolved_venv = Path(venv_dir).expanduser()
    for raw in (sys.executable, sys.prefix):
        if not raw:
            continue
        try:
            parent = Path(raw).expanduser().parent.resolve()
            if parent.is_relative_to(resolved_venv):
                return True
            if Path(raw).expanduser().resolve().is_relative_to(resolved_venv):
                return True
        except (OSError, ValueError):
            continue
    return False


def ensure_git() -> str:
    """Confirm Git is available on PATH (required for repo Scope Guard)."""
    if not shutil.which("git"):
        raise SetupError(
            "Git is required on PATH for Antigravity-Delegator-MCP Scope Guard checks."
        )
    return "Git available on PATH."


class SetupError(RuntimeError):
    """An actionable setup failure."""


class UninstallError(RuntimeError):
    """An actionable uninstall failure."""


# ---------------------------------------------------------------------------
# Default paths (resolved at call time so Path.home monkeypatching works)
# ---------------------------------------------------------------------------


def default_settings_file() -> Path:
    raw = os.environ.get("DELEGATION_SETTINGS_FILE", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".gemini" / "config" / "antigravity-delegation-mcp-settings.json"


def default_managed_opencode_dir() -> Path:
    raw = os.environ.get("DELEGATION_MANAGED_OPENCODE_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".gemini" / "runtime" / RUNTIME_DIRNAME / "opencode"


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


def default_mcp_config_path() -> Path:
    return Path.home() / ".gemini" / "config" / "mcp_config.json"


def default_plugin_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "plugins" / PLUGIN_NAME


def default_skill_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "skills" / SKILL_NAME


def default_state_file() -> Path:
    for name in (
        "DELEGATION_STATE_FILE",
        "DELEGATION_DELEGATOR_STATE_FILE",
        "OPENCODE_DELEGATOR_STATE_FILE",
    ):
        raw = os.environ.get(name, "").strip()
        if raw:
            return Path(raw).expanduser()
    return Path.home() / ".gemini" / "config" / "agy-opencode-state.json"


def default_mcp_cache_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity" / "mcp" / SERVER_NAME


def default_runtime_dir() -> Path:
    raw = os.environ.get("DELEGATION_RUNTIME_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".gemini" / "run" / RUNTIME_DIRNAME


def default_rules_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "rules"


# ---------------------------------------------------------------------------
# Shared filesystem / platform helpers
# ---------------------------------------------------------------------------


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
        raise SetupError(
            "--timeout-seconds must be a positive integer (seconds) or -1 for no timeout."
        )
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
    """Return the supported OpenCode version (pyproject or installed fallback)."""
    candidates: list[Path] = []
    if pyproject_path is not None:
        path = Path(pyproject_path)
        if path.is_dir():
            path = path / "pyproject.toml"
        candidates.append(path)
    else:
        try:
            source = _source_root()
        except Exception:
            source = None
        if source is not None:
            candidates.append(source / "pyproject.toml")
    for path in candidates:
        try:
            with path.open("rb") as handle:
                data = tomllib.load(handle)
        except Exception:
            continue
        tool = data.get("tool")
        if not isinstance(tool, dict):
            continue
        config = tool.get("agy_opencode_mcp")
        if not isinstance(config, dict):
            continue
        raw = config.get(SUPPORTED_OPENCODE_VERSION_KEY)
        if isinstance(raw, str) and raw.strip():
            return raw.strip().lstrip("vV")
    try:
        from .patcher.interfaces import get_supported_opencode_version as _pkg_version

        return _pkg_version()
    except Exception:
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


# ---------------------------------------------------------------------------
# Package/asset discovery & OpenCode location persistence
# ---------------------------------------------------------------------------


def _source_root() -> Path | None:
    """Return the current source checkout root when running from one."""
    try:
        dist = importlib.metadata.distribution(PROJECT_NAME)
        raw = dist.read_text("direct_url.json")
        if raw:
            data = json.loads(raw)
            url = data.get("url")
            if isinstance(url, str) and url.startswith("file://"):
                parsed = urllib.parse.urlsplit(url)
                candidate = Path(urllib.request.url2pathname(parsed.path))
                if (
                    candidate.is_dir()
                    and (candidate / "pyproject.toml").is_file()
                    and (candidate / "src" / PACKAGE_NAME).is_dir()
                ):
                    return candidate.resolve()
    except Exception:
        pass
    candidate = Path(__file__).resolve().parents[2]
    if (
        (candidate / "pyproject.toml").is_file()
        and (candidate / "src" / PACKAGE_NAME).is_dir()
    ):
        return candidate.resolve()
    return None


def _persist_opencode_location(
    settings_file: Path,
    *,
    binary_path: str,
    managed: bool,
    version: str | None,
) -> None:
    from .settings import save_opencode_location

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
    from .harness.runtime import detect_existing_opencode, is_path_inside_managed_dir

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
    """Detect existing OpenCode, install managed binary ONLY if missing, store location."""
    del install_prerequisites, npm_bin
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

    if detected_info is None:
        if dry_run:
            return (
                f"No OpenCode CLI detected. Would install managed OpenCode {target_label} "
                f"into {resolved_managed_dir}."
            )
        from .harness.runtime import install_managed_opencode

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
        from .harness.runtime import install_managed_opencode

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


# ---------------------------------------------------------------------------
# MCP config and plugin/skill installation
# ---------------------------------------------------------------------------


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

    from .model_setup import run_model_setup_wizard

    ui_mode = ui if ui in {"auto", "window", "cli"} else "auto"
    result = run_model_setup_wizard(
        settings_file,
        ui=ui_mode,  # type: ignore[arg-type]
        managed_dir=managed_opencode_dir,
        input_fn=input_fn,
        output_fn=output_fn,
    )
    return result.message


# ---------------------------------------------------------------------------
# Setup action
# ---------------------------------------------------------------------------


def run_setup(
    *,
    dry_run: bool = False,
    force: bool = False,
    skip_opencode: bool = False,
    skip_model_setup: bool = False,
    model_ui: str = "auto",
    yes: bool = False,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    target_repos: Sequence[Path] = (),
    config_path: Path | None = None,
    plugin_dir: Path | None = None,
    skill_dir: Path | None = None,
    settings_file: Path | None = None,
    managed_opencode_dir: Path | None = None,
) -> dict[str, Any]:
    """Configure Antigravity for the currently installed ``agy-opencode-mcp`` entrypoint.

    Unlike ``scripts/setup.py``, this function never creates a nested virtual
    environment and reads plugin/skill files from wheel-bundled package assets.
    """
    timeout_seconds = _validate_timeout_seconds(timeout_seconds)
    steps: list[str] = []

    steps.append(ensure_git())
    executable = resolve_current_entrypoint()
    steps.append(f"Resolved MCP entrypoint: {executable}")

    resolved_settings = (
        Path(settings_file).expanduser()
        if settings_file is not None
        else default_settings_file()
    )
    resolved_managed_opencode = (
        Path(managed_opencode_dir).expanduser()
        if managed_opencode_dir is not None
        else default_managed_opencode_dir()
    )
    resolved_config = (
        Path(config_path).expanduser()
        if config_path is not None
        else default_mcp_config_path()
    )
    resolved_plugin = (
        Path(plugin_dir).expanduser()
        if plugin_dir is not None
        else default_plugin_dir()
    )
    resolved_skill = (
        Path(skill_dir).expanduser()
        if skill_dir is not None
        else default_skill_dir()
    )

    try:
        opencode_message = ensure_opencode(
            yes=yes,
            dry_run=dry_run,
            skip=skip_opencode,
            managed_opencode_dir=resolved_managed_opencode,
            settings_file=resolved_settings,
        )
        steps.append(opencode_message)
        if not skip_model_setup:
            steps.append(
                configure_models(
                    resolved_settings,
                    yes=yes,
                    dry_run=dry_run,
                    skip=False,
                    ui=model_ui,
                    managed_opencode_dir=resolved_managed_opencode,
                )
            )
        steps.append(
            install_mcp_config(
                resolved_config,
                executable,
                timeout_seconds=timeout_seconds,
                force=force,
                dry_run=dry_run,
            )
        )
        with bundled_plugin_source() as plugin_src:
            steps.append(
                install_plugin(
                    plugin_src,
                    resolved_plugin,
                    force=force,
                    dry_run=dry_run,
                )
            )
        with bundled_skill_source() as skill_src:
            steps.append(
                install_skill(
                    skill_src,
                    resolved_skill,
                    force=force,
                    dry_run=dry_run,
                )
            )
        for target in target_repos:
            steps.append(update_target_gitignore(target, dry_run=dry_run))
    except SetupError:
        raise
    except Exception as exc:  # pragma: no cover - defensive wrapper
        raise SetupError(str(exc)) from exc

    return {
        "ok": True,
        "command": "setup",
        "dry_run": dry_run,
        "executable": str(executable),
        "config_path": str(resolved_config),
        "plugin_dir": str(resolved_plugin),
        "skill_dir": str(resolved_skill),
        "settings_file": str(resolved_settings),
        "managed_opencode_dir": str(resolved_managed_opencode),
        "timeout_seconds": timeout_seconds,
        "opencode": opencode_message,
        "steps": steps,
        "messages": steps,
        "supported_opencode_version": get_supported_opencode_version(),
    }


# ---------------------------------------------------------------------------
# Uninstall actions
# ---------------------------------------------------------------------------


def _remove_tree_with_retry(
    path: Path,
    *,
    delays: tuple[float, ...] = (0.05, 0.1, 0.2, 0.4),
) -> None:
    for delay in delays:
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            time.sleep(delay)
    shutil.rmtree(path)


def uninstall_mcp_config(config_path: Path, *, dry_run: bool = False) -> str:
    """Remove only our MCP server entry, preserving everything else."""
    if not config_path.exists():
        return f"MCP registration is already absent: {config_path}"

    try:
        with config_path.open("r", encoding="utf-8-sig", newline="") as handle:
            raw_text = handle.read()
    except OSError as exc:
        raise UninstallError(f"Cannot read MCP configuration {config_path}: {exc}") from exc

    if not raw_text.strip():
        return f"MCP registration is already absent: {config_path}"

    try:
        loaded = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise UninstallError(
            f"Cannot read valid JSON from {config_path}: {exc}"
        ) from exc

    if not isinstance(loaded, dict):
        raise UninstallError(f"MCP configuration must be a JSON object: {config_path}")

    servers = loaded.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise UninstallError(f"mcpServers must be a JSON object: {config_path}")

    present_names = [
        name for name in (SERVER_NAME, *LEGACY_SERVER_NAMES) if name in servers
    ]
    if not present_names:
        return f"MCP registration is already absent: {config_path}"

    if dry_run:
        return f"Would remove MCP registration: {config_path}"

    backup = _backup_path(config_path)
    shutil.copy2(config_path, backup)
    print(f"Backed up MCP configuration: {backup}")

    for name in present_names:
        del servers[name]
    loaded["mcpServers"] = servers
    _atomic_write(config_path, json.dumps(loaded, indent=2, ensure_ascii=False) + "\n")
    return f"Removed MCP registration: {config_path}"


def _remove_managed_dir(destination: Path, label: str, *, dry_run: bool = False) -> str:
    """Remove a managed directory (or symlink) if present."""
    title = label[0].upper() + label[1:]
    if destination.is_symlink():
        if dry_run:
            return f"Would remove {label}: {destination}"
        destination.unlink()
        return f"Removed {label}: {destination}"

    if not destination.exists():
        return f"{title} is already absent: {destination}"

    if not destination.is_dir():
        raise UninstallError(f"{title} destination is not a directory: {destination}")

    if dry_run:
        return f"Would remove {label}: {destination}"

    try:
        _remove_tree_with_retry(destination)
    except OSError as exc:
        raise UninstallError(
            f"Could not remove {label} {destination} "
            f"(close any program using it and retry): {exc}"
        ) from exc
    return f"Removed {label}: {destination}"


def uninstall_plugin(destination: Path, *, dry_run: bool = False) -> str:
    """Remove the companion plugin directory if it is installed."""
    return _remove_managed_dir(destination, "companion plugin", dry_run=dry_run)


def uninstall_skill(destination: Path, *, dry_run: bool = False) -> str:
    """Remove the standalone antigravity-delegation-mcp skill directory if installed."""
    return _remove_managed_dir(destination, "standalone skill", dry_run=dry_run)


def uninstall_state_file(state_file: Path, *, dry_run: bool = False) -> str:
    """Remove the persisted delegator toggle state file if it is present."""
    if state_file.is_dir() and not state_file.is_symlink():
        raise UninstallError(f"Delegator state file path is a directory: {state_file}")
    if not state_file.exists() and not state_file.is_symlink():
        return f"Delegator state file is already absent: {state_file}"
    if dry_run:
        return f"Would remove delegator state file: {state_file}"
    try:
        state_file.unlink()
    except FileNotFoundError:
        return f"Delegator state file is already absent: {state_file}"
    except OSError as exc:
        raise UninstallError(
            f"Could not remove delegator state file {state_file}: {exc}"
        ) from exc
    return f"Removed delegator state file: {state_file}"


def uninstall_mcp_cache(cache_dir: Path, *, dry_run: bool = False) -> str:
    """Remove Antigravity's cached MCP schema directory if present."""
    return _remove_managed_dir(cache_dir, "MCP schema cache", dry_run=dry_run)


def uninstall_runtime_dir(destination: Path, *, dry_run: bool = False) -> str:
    """Remove the owner-manifest runtime registry directory if present."""
    return _remove_managed_dir(destination, "runtime directory", dry_run=dry_run)


def uninstall_settings_file(settings_file: Path, *, dry_run: bool = False) -> str:
    """Remove the persisted model & OpenCode-location settings file if present."""
    if settings_file.is_dir() and not settings_file.is_symlink():
        raise UninstallError(f"Settings file path is a directory: {settings_file}")
    if not settings_file.exists() and not settings_file.is_symlink():
        return f"Settings file is already absent: {settings_file}"
    if dry_run:
        return f"Would remove settings file: {settings_file}"
    try:
        settings_file.unlink()
    except FileNotFoundError:
        return f"Settings file is already absent: {settings_file}"
    except OSError as exc:
        raise UninstallError(f"Could not remove settings file {settings_file}: {exc}") from exc
    return f"Removed settings file: {settings_file}"


def _is_managed_config_rule(path: Path) -> bool:
    """Return True if ``path`` is a delegation policy rule owned by this MCP."""
    if path.name == POLICY_RULE_FILENAME:
        return True
    if path.suffix.lower() != ".md" or not path.is_file():
        return False
    try:
        snippet = path.read_text(encoding="utf-8", errors="ignore")[:4096]
    except OSError:
        return False
    allowed = {name.lower() for name in MANAGED_RULE_MCP_NAMES}
    match = _RULE_FRONTMATTER_RE.match(snippet)
    if match:
        for raw_line in match.group(1).splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or ":" not in line:
                continue
            key, value = line.split(":", 1)
            key = key.strip().lower()
            value = value.strip().strip('"').strip("'").lower()
            if key in {"mcp", "managed_by"} and value in allowed:
                return True
    lowered = snippet.lower()
    return any(f"<!-- managed-by: {name}" in lowered for name in allowed)


def uninstall_config_rules(rules_dir: Path, *, dry_run: bool = False) -> str:
    """Remove MCP-managed global delegation policy rules under `~/.gemini/config/rules/`."""
    if rules_dir.is_file() or (rules_dir.is_symlink() and not rules_dir.is_dir()):
        raise UninstallError(f"Global config rules path is not a directory: {rules_dir}")
    if not rules_dir.exists():
        return f"Global delegation policy rules are already absent: {rules_dir}"

    try:
        entries = sorted(rules_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        raise UninstallError(
            f"Cannot read global config rules directory {rules_dir}: {exc}"
        ) from exc

    matched: list[Path] = []
    for entry in entries:
        if entry.is_dir() and not entry.is_symlink():
            continue
        if _is_managed_config_rule(entry):
            matched.append(entry)

    if not matched:
        return f"Global delegation policy rules are already absent: {rules_dir}"

    messages: list[str] = []
    for rule_path in matched:
        if dry_run:
            messages.append(f"Would remove global delegation rule: {rule_path}")
            continue
        try:
            rule_path.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise UninstallError(
                f"Could not remove global delegation rule {rule_path}: {exc}"
            ) from exc
        messages.append(f"Removed global delegation rule: {rule_path}")
    return (
        "\n".join(messages)
        if messages
        else f"Global delegation policy rules are already absent: {rules_dir}"
    )


def _cleanup_runtime_parent(parent: Path) -> None:
    """Remove the managed runtime parent directory only when it is empty."""
    try:
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass


def _normalize_managed_path(path: Path) -> Path:
    """Expand user, reject '..' traversal segments, and normalize a managed path."""
    raw = Path(path).expanduser()
    if ".." in raw.parts:
        raise UninstallError(
            f"Refusing to remove path containing '..' traversal: {raw}."
        )
    return Path(os.path.normpath(str(raw)))


def uninstall_managed_opencode(managed_opencode_dir: Path, *, dry_run: bool = False) -> str:
    """Remove ONLY the MCP-managed OpenCode directory (`.../antigravity-delegation-mcp/opencode`).

    Safety invariant: NEVER removes any externally installed user OpenCode binary
    or shared global OpenCode config/data (`~/.config/opencode`, `~/.local/share/opencode`).
    """
    resolved = _normalize_managed_path(managed_opencode_dir)
    parts = [p.lower() for p in resolved.parts]
    if len(parts) < 2 or parts[-2:] != [RUNTIME_DIRNAME.lower(), "opencode"]:
        raise UninstallError(
            "Refusing to remove non-managed OpenCode path: "
            f"{resolved} (expected .../antigravity-delegation-mcp/opencode)."
        )
    message = _remove_managed_dir(resolved, "MCP-managed OpenCode binary", dry_run=dry_run)
    if not dry_run:
        _cleanup_runtime_parent(resolved.parent)
    return message


def uninstall_managed_venv(managed_venv_dir: Path, *, dry_run: bool = False) -> str:
    """Remove ONLY the MCP-managed runtime venv (`.../antigravity-delegation-mcp/venv`)."""
    resolved = _normalize_managed_path(managed_venv_dir)
    parts = [p.lower() for p in resolved.parts]
    if len(parts) < 2 or parts[-2:] != [RUNTIME_DIRNAME.lower(), "venv"]:
        raise UninstallError(
            "Refusing to remove non-managed virtual environment path: "
            f"{resolved} (expected .../antigravity-delegation-mcp/venv)."
        )
    message = _remove_managed_dir(
        resolved, "MCP-managed runtime virtual environment", dry_run=dry_run
    )
    if not dry_run:
        _cleanup_runtime_parent(resolved.parent)
    return message


def uninstall_log_dir(log_dir: Path, *, dry_run: bool = False) -> str:
    """Remove ONLY the MCP runtime log directory (`.../antigravity-delegation-mcp/logs`)."""
    resolved = _normalize_managed_path(log_dir)
    parts = [p.lower() for p in resolved.parts]
    if len(parts) < 2 or parts[-2:] != [RUNTIME_DIRNAME.lower(), "logs"]:
        raise UninstallError(
            "Refusing to remove non-managed log directory: "
            f"{resolved} (expected .../antigravity-delegation-mcp/logs)."
        )
    message = _remove_managed_dir(resolved, "MCP runtime log directory", dry_run=dry_run)
    if not dry_run:
        _cleanup_runtime_parent(resolved.parent)
    return message


def _uninstall_git_root(target: Path) -> Path:
    if not target.is_dir():
        raise UninstallError(f"Target repository directory does not exist: {target}")
    result = subprocess.run(
        ["git", "-C", str(target), "rev-parse", "--show-toplevel"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "not a Git work tree"
        raise UninstallError(f"Invalid target repository {target}: {detail}")
    return Path(result.stdout.strip()).resolve()


def clean_target_gitignore(target: Path, *, dry_run: bool = False) -> str:
    """Remove only the audit entries setup.py appended to a Git work tree."""
    root = _uninstall_git_root(target.expanduser().resolve())
    ignore_path = root / ".gitignore"
    if not ignore_path.exists():
        return f"Target .gitignore is already clean: {ignore_path}"

    try:
        with ignore_path.open("r", encoding="utf-8", newline="") as handle:
            content = handle.read()
    except OSError as exc:
        raise UninstallError(f"Cannot read target .gitignore {ignore_path}: {exc}") from exc

    removable = set(IGNORE_ENTRIES) | {IGNORE_MARKER}
    kept: list[str] = []
    removed = False
    for line in content.splitlines(keepends=True):
        if line.rstrip("\r\n").strip() in removable:
            removed = True
            continue
        kept.append(line)

    if not removed:
        return f"Target .gitignore is already clean: {ignore_path}"

    if dry_run:
        return f"Would clean target .gitignore: {ignore_path}"

    _atomic_write(ignore_path, "".join(kept))
    return f"Cleaned target .gitignore: {ignore_path}"


def _remove_venv_impl(
    *,
    dry_run: bool = False,
    repo_root: Path | None = None,
    venv_dir: Path | None = None,
    egg_info_dir: Path | None = None,
) -> str:
    root = (
        Path(repo_root).expanduser()
        if repo_root is not None
        else _source_root()
    )
    if venv_dir is not None:
        venv = Path(venv_dir).expanduser()
    elif root is not None:
        venv = root / ".venv"
    else:
        return "Repository virtual environment is not applicable (installed wheel without a source checkout)."
    if egg_info_dir is not None:
        egg = Path(egg_info_dir).expanduser()
    elif root is not None:
        egg = root / "src" / "agy_opencode_delegation_mcp.egg-info"
    else:
        egg = None
    targets: list[Path] = [venv]
    if egg is not None:
        targets.append(egg)
    messages: list[str] = []
    for target in targets:
        if target.is_symlink():
            if dry_run:
                messages.append(f"Would remove: {target}")
            else:
                target.unlink()
                messages.append(f"Removed: {target}")
            continue
        if not target.exists():
            messages.append(f"Already absent: {target}")
            continue
        if dry_run:
            messages.append(f"Would remove: {target}")
            continue
        try:
            if target.is_dir():
                _remove_tree_with_retry(target)
            else:
                target.unlink()
        except OSError as exc:
            raise UninstallError(f"Could not remove {target}: {exc}") from exc
        messages.append(f"Removed: {target}")
    return "\n".join(messages)


def remove_venv(
    *,
    dry_run: bool = False,
    repo_root: Path | None = None,
    venv_dir: Path | None = None,
    egg_info_dir: Path | None = None,
) -> str:
    """Remove the repository .venv and editable-install metadata when requested."""
    return _remove_venv_impl(
        dry_run=dry_run,
        repo_root=repo_root,
        venv_dir=venv_dir,
        egg_info_dir=egg_info_dir,
    )


def run_uninstall(
    *,
    dry_run: bool = False,
    keep_logs: bool = False,
    remove_venv: bool = False,
    repo_root: Path | None = None,
    target_repos: Sequence[Path] = (),
    config_path: Path | None = None,
    plugin_dir: Path | None = None,
    skill_dir: Path | None = None,
    state_file: Path | None = None,
    mcp_cache_dir: Path | None = None,
    runtime_dir: Path | None = None,
    settings_file: Path | None = None,
    rules_dir: Path | None = None,
    managed_opencode_dir: Path | None = None,
    managed_venv_dir: Path | None = None,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """Run the full uninstall workflow and return a structured payload."""
    home = Path.home()
    resolved_config = (
        Path(config_path).expanduser()
        if config_path is not None
        else home / ".gemini" / "config" / "mcp_config.json"
    )
    resolved_plugin = (
        Path(plugin_dir).expanduser()
        if plugin_dir is not None
        else home / ".gemini" / "config" / "plugins" / PLUGIN_NAME
    )
    resolved_skill = (
        Path(skill_dir).expanduser()
        if skill_dir is not None
        else home / ".gemini" / "config" / "skills" / SKILL_NAME
    )
    resolved_state = (
        Path(state_file).expanduser()
        if state_file is not None
        else default_state_file()
    )
    resolved_cache = (
        Path(mcp_cache_dir).expanduser()
        if mcp_cache_dir is not None
        else default_mcp_cache_dir()
    )
    resolved_runtime = (
        Path(runtime_dir).expanduser()
        if runtime_dir is not None
        else default_runtime_dir()
    )
    resolved_settings = (
        Path(settings_file).expanduser()
        if settings_file is not None
        else default_settings_file()
    )
    resolved_rules = (
        Path(rules_dir).expanduser()
        if rules_dir is not None
        else default_rules_dir()
    )
    resolved_managed_opencode = (
        Path(managed_opencode_dir).expanduser()
        if managed_opencode_dir is not None
        else default_managed_opencode_dir()
    )
    resolved_managed_venv = (
        Path(managed_venv_dir).expanduser()
        if managed_venv_dir is not None
        else default_managed_venv_dir()
    )
    resolved_log_dir = (
        Path(log_dir).expanduser()
        if log_dir is not None
        else default_log_dir()
    )

    legacy_plugin_dirs = (
        []
        if plugin_dir is not None
        else [
            (home / ".gemini" / "config" / "plugins" / name).expanduser()
            for name in LEGACY_PLUGIN_NAMES
        ]
    )
    legacy_skill_dirs = (
        []
        if skill_dir is not None
        else [
            (home / ".gemini" / "config" / "skills" / name).expanduser()
            for name in LEGACY_SKILL_NAMES
        ]
    )
    legacy_cache_dirs = (
        []
        if mcp_cache_dir is not None
        else [
            (home / ".gemini" / "antigravity" / "mcp" / name).expanduser()
            for name in LEGACY_SERVER_NAMES
        ]
    )
    legacy_runtime_dirs = (
        []
        if runtime_dir is not None
        else [
            (home / ".gemini" / "run" / name).expanduser()
            for name in LEGACY_RUNTIME_DIRNAMES
        ]
    )

    messages: list[str] = []
    results: dict[str, str] = {}

    def record(key: str, message: str) -> None:
        results[key] = message
        messages.append(message)

    record("mcp_config", uninstall_mcp_config(resolved_config, dry_run=dry_run))
    record("plugin", uninstall_plugin(resolved_plugin, dry_run=dry_run))
    record("skill", uninstall_skill(resolved_skill, dry_run=dry_run))
    record("state_file", uninstall_state_file(resolved_state, dry_run=dry_run))
    record("settings_file", uninstall_settings_file(resolved_settings, dry_run=dry_run))
    record("rules", uninstall_config_rules(resolved_rules, dry_run=dry_run))
    record("mcp_cache", uninstall_mcp_cache(resolved_cache, dry_run=dry_run))
    record("runtime_dir", uninstall_runtime_dir(resolved_runtime, dry_run=dry_run))
    record(
        "managed_opencode",
        uninstall_managed_opencode(resolved_managed_opencode, dry_run=dry_run),
    )
    if _is_current_python_in_venv(resolved_managed_venv):
        record(
            "managed_venv",
            (
                "Skipped removing active managed runtime venv while running inside it: "
                f"{resolved_managed_venv}. Exit this environment and delete that folder "
                "(or run uninstall from an external Python) to finish cleanup."
            ),
        )
    else:
        record(
            "managed_venv",
            uninstall_managed_venv(resolved_managed_venv, dry_run=dry_run),
        )
    if keep_logs:
        log_message = f"Kept MCP runtime log directory (--keep-logs): {resolved_log_dir}"
    else:
        log_message = uninstall_log_dir(resolved_log_dir, dry_run=dry_run)
    record("log_dir", log_message)

    for legacy_dir in legacy_plugin_dirs:
        if legacy_dir.is_symlink() or legacy_dir.exists():
            record("legacy_plugin", uninstall_plugin(legacy_dir, dry_run=dry_run))
    for legacy_dir in legacy_skill_dirs:
        if legacy_dir.is_symlink() or legacy_dir.exists():
            record("legacy_skill", uninstall_skill(legacy_dir, dry_run=dry_run))
    for legacy_dir in legacy_cache_dirs:
        if legacy_dir.is_symlink() or legacy_dir.exists():
            record("legacy_cache", uninstall_mcp_cache(legacy_dir, dry_run=dry_run))
    for legacy_dir in legacy_runtime_dirs:
        if legacy_dir.is_symlink() or legacy_dir.exists():
            record("legacy_runtime", uninstall_runtime_dir(legacy_dir, dry_run=dry_run))
    for target in target_repos:
        record("gitignore", clean_target_gitignore(target, dry_run=dry_run))
    if remove_venv:
        record(
            "repo_venv",
            _remove_venv_impl(dry_run=dry_run, repo_root=repo_root),
        )

    return {
        "ok": True,
        "command": "uninstall",
        "dry_run": dry_run,
        "keep_logs": keep_logs,
        "config_path": str(resolved_config),
        "plugin_dir": str(resolved_plugin),
        "skill_dir": str(resolved_skill),
        "state_file": str(resolved_state),
        "mcp_cache_dir": str(resolved_cache),
        "runtime_dir": str(resolved_runtime),
        "settings_file": str(resolved_settings),
        "rules_dir": str(resolved_rules),
        "managed_opencode_dir": str(resolved_managed_opencode),
        "managed_venv_dir": str(resolved_managed_venv),
        "log_dir": str(resolved_log_dir),
        "steps": messages,
        "messages": messages,
        "results": results,
    }


# ---------------------------------------------------------------------------
# Parsers, run helpers, and CLI entrypoint
# ---------------------------------------------------------------------------


def add_setup_arguments(
    parser: argparse.ArgumentParser, *, standalone: bool = True
) -> argparse.ArgumentParser:
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Approve OpenCode CLI installation/upgrade without prompting",
    )
    parser.add_argument("--dry-run", action="store_true", help="Show changes without writing files")
    parser.add_argument(
        "--force", action="store_true", help="Back up and replace an existing server/plugin installation"
    )
    parser.add_argument(
        "--skip-opencode",
        action="store_true",
        help="Skip checking, installing, or upgrading the OpenCode CLI",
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
    parser.add_argument(
        "--target-repo",
        action="append",
        default=[],
        type=Path,
        help="Add recommended .gitignore entries to this Git work tree; repeatable",
    )
    parser.add_argument("--skip-model-setup", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--model-ui",
        choices=("auto", "window", "cli"),
        default="auto",
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--config-path", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--plugin-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--skill-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--settings-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--managed-opencode-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=False if standalone else argparse.SUPPRESS,
    )
    return parser


def build_setup_parser(prog: str = "agy-opencode setup") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Install and register Antigravity-Delegator-MCP.",
    )
    return add_setup_arguments(parser, standalone=True)


def add_uninstall_arguments(
    parser: argparse.ArgumentParser, *, standalone: bool = True
) -> argparse.ArgumentParser:
    parser.add_argument("--dry-run", action="store_true", help="Show changes without writing files")
    parser.add_argument(
        "--keep-logs",
        action="store_true",
        dest="keep_logs",
        help="Keep rotated runtime logs under ~/.gemini/runtime/antigravity-delegation-mcp/logs",
    )
    parser.add_argument(
        "--remove-venv",
        action="store_true",
        help="Also remove the repository .venv and editable-install metadata",
    )
    parser.add_argument(
        "--target-repo",
        action="append",
        default=[],
        type=Path,
        help="Remove recommended .gitignore entries from this Git work tree; repeatable",
    )
    parser.add_argument("--install-prerequisites", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--repo-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--config-path", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--plugin-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--skill-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--state-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--mcp-cache-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--runtime-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--settings-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--rules-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--managed-opencode-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--managed-venv-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--log-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=False if standalone else argparse.SUPPRESS,
    )
    return parser


def build_uninstall_parser(prog: str = "agy-opencode uninstall") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Uninstall and deregister Antigravity-Delegator-MCP.",
    )
    return add_uninstall_arguments(parser, standalone=True)


def setup_from_args(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    json_output = bool(getattr(args, "json_output", False))
    context = (
        contextlib.redirect_stdout(io.StringIO())
        if json_output
        else contextlib.nullcontext()
    )
    try:
        with context:
            payload = run_setup(
                dry_run=bool(getattr(args, "dry_run", False)),
                force=bool(getattr(args, "force", False)),
                skip_opencode=bool(getattr(args, "skip_opencode", False)),
                skip_model_setup=bool(getattr(args, "skip_model_setup", False)),
                model_ui=str(getattr(args, "model_ui", "auto") or "auto"),
                yes=bool(getattr(args, "yes", False)),
                timeout_seconds=int(getattr(args, "timeout_seconds", DEFAULT_TIMEOUT_SECONDS)),
                target_repos=tuple(getattr(args, "target_repo", None) or ()),
                config_path=getattr(args, "config_path", None),
                plugin_dir=getattr(args, "plugin_dir", None),
                skill_dir=getattr(args, "skill_dir", None),
                settings_file=getattr(args, "settings_file", None),
                managed_opencode_dir=getattr(args, "managed_opencode_dir", None),
            )
    except SetupError as exc:
        return {"ok": False, "command": "setup", "error": str(exc)}, 1
    payload["command"] = "setup"
    return payload, 0


def uninstall_from_args(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    json_output = bool(getattr(args, "json_output", False))
    context = (
        contextlib.redirect_stdout(io.StringIO())
        if json_output
        else contextlib.nullcontext()
    )
    try:
        with context:
            payload = run_uninstall(
                dry_run=bool(getattr(args, "dry_run", False)),
                keep_logs=bool(getattr(args, "keep_logs", False)),
                remove_venv=bool(getattr(args, "remove_venv", False)),
                repo_root=getattr(args, "repo_root", None),
                target_repos=tuple(getattr(args, "target_repo", None) or ()),
                config_path=getattr(args, "config_path", None),
                plugin_dir=getattr(args, "plugin_dir", None),
                skill_dir=getattr(args, "skill_dir", None),
                state_file=getattr(args, "state_file", None),
                mcp_cache_dir=getattr(args, "mcp_cache_dir", None),
                runtime_dir=getattr(args, "runtime_dir", None),
                settings_file=getattr(args, "settings_file", None),
                rules_dir=getattr(args, "rules_dir", None),
                managed_opencode_dir=getattr(args, "managed_opencode_dir", None),
                managed_venv_dir=getattr(args, "managed_venv_dir", None),
                log_dir=getattr(args, "log_dir", None),
            )
    except UninstallError as exc:
        return {"ok": False, "command": "uninstall", "error": str(exc)}, 1
    payload["command"] = "uninstall"
    return payload, 0


def emit_install_payload(payload: dict[str, Any], *, json_output: bool = False) -> None:
    if json_output:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    if payload.get("error"):
        print(f"error: {payload['error']}", file=sys.stderr)
        return
    for message in payload.get("steps") or payload.get("messages") or []:
        print(message)
    command = payload.get("command")
    if command == "setup":
        print(
            "\nDry run complete; no setup files were changed."
            if payload.get("dry_run")
            else "\nSetup complete."
        )
        print(f"MCP entrypoint: {payload.get('executable')}")
        print(f"MCP configuration: {payload.get('config_path')}")
        print(f"MCP timeoutSeconds: {payload.get('timeout_seconds')}")
        print(f"Companion plugin: {payload.get('plugin_dir')}")
        print(f"Standalone skill: {payload.get('skill_dir')}")
        if not payload.get("dry_run"):
            print("Restart Antigravity to load the MCP server, companion plugin, and standalone skill.")
    elif command == "uninstall":
        print(
            "\nDry run complete; no uninstall files were changed."
            if payload.get("dry_run")
            else "\nUninstall complete."
        )
        print(f"MCP configuration: {payload.get('config_path')}")
        print(f"Companion plugin: {payload.get('plugin_dir')}")
        print(f"Standalone skill: {payload.get('skill_dir')}")
        print(f"MCP-managed runtime venv: {payload.get('managed_venv_dir')}")
        if payload.get("keep_logs"):
            print(f"MCP runtime logs (kept): {payload.get('log_dir')}")
        else:
            print(f"MCP runtime logs: {payload.get('log_dir')}")
        if not payload.get("dry_run"):
            print(
                "Restart Antigravity to apply removal of the MCP server, "
                "companion plugin, and standalone skill."
            )


def main(argv: Sequence[str] | None = None) -> int:
    """Run the installer CLI (`setup` default or `uninstall`)."""
    raw = list(sys.argv[1:] if argv is None else argv)
    command = "setup"
    if raw and raw[0] in {"setup", "uninstall"}:
        command = raw.pop(0)
    elif raw and raw[0] in {"-h", "--help"}:
        # Show combined help without failing.
        print("usage: agy-opencode (setup|uninstall) [options]")
        build_setup_parser().print_help()
        print()
        build_uninstall_parser().print_help()
        return 0
    if command == "uninstall":
        args = build_uninstall_parser().parse_args(raw)
        payload, rc = uninstall_from_args(args)
    else:
        args = build_setup_parser().parse_args(raw)
        payload, rc = setup_from_args(args)
    emit_install_payload(payload, json_output=bool(getattr(args, "json_output", False)))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
