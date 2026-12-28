"""Pure-Python managed OpenCode runtime discovery, provisioning, and isolation.

Installs the pinned supported OpenCode binary into
`~/.gemini/runtime/antigravity-delegation-mcp/opencode/` ONLY when no OpenCode
binary is already detected on the machine, using pure stdlib HTTPS download +
SHA-512 verification (zero Node.js / npm prerequisite across Windows, macOS,
and Linux).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..settings import read_opencode_location
from .adapter import ManagedRuntimeInfo

MANAGED_RUNTIME_DIRNAME = "antigravity-delegation-mcp"
MANAGED_OPENCODE_SUBDIR = "opencode"
NPM_REGISTRY_BASE = "https://registry.npmjs.org"
MANIFEST_FILENAME = "manifest.json"
_USER_AGENT = "antigravity-delegator-mcp-runtime"


def default_managed_opencode_dir() -> Path:
    """Return the canonical MCP-managed OpenCode directory:
    `~/.gemini/runtime/antigravity-delegation-mcp/opencode/`."""
    override = os.environ.get("DELEGATION_MANAGED_OPENCODE_DIR")
    if override and override.strip():
        return Path(override.strip()).expanduser()
    return (
        Path.home()
        / ".gemini"
        / "runtime"
        / MANAGED_RUNTIME_DIRNAME
        / MANAGED_OPENCODE_SUBDIR
    )


def managed_binary_path(
    install_dir: Path | None = None,
    *,
    system: str | None = None,
) -> Path:
    """Return the expected managed OpenCode executable path inside `install_dir`."""
    root = Path(install_dir).expanduser() if install_dir is not None else default_managed_opencode_dir()
    plat = (system or sys.platform).lower()
    name = "opencode.exe" if plat.startswith("win") else "opencode"
    return root / "bin" / name


def is_path_inside_managed_dir(
    candidate: str | Path,
    managed_dir: Path | None = None,
) -> bool:
    """Return True iff `candidate` resolves inside the MCP-managed OpenCode directory."""
    try:
        root = (
            Path(managed_dir).expanduser().resolve()
            if managed_dir is not None
            else default_managed_opencode_dir().resolve()
        )
        resolved = Path(candidate).expanduser().resolve()
        resolved.relative_to(root)
        return True
    except (OSError, ValueError, NotImplementedError):
        return False


def _resolve_windows_cmd_to_native(cmd_path: str) -> str:
    native = (
        Path(cmd_path).parent
        / "node_modules"
        / "@opencode"
        / "cli"
        / "bin"
        / "opencode.exe"
    )
    if native.is_file():
        return str(native)
    return cmd_path


def detect_existing_opencode(
    *,
    configured: str | None = None,
    settings_file: Path | None = None,
    managed_dir: Path | None = None,
) -> tuple[str, bool] | None:
    """Locate an already-installed OpenCode binary without installing anything.

    Returns `(binary_path, is_managed)` or `None` when not found.
    Resolution precedence:
    1. Explicit `configured` / `OPENCODE_BIN`
    2. Stored `opencode_location.path` in settings file (if it exists on disk)
    3. Managed binary inside `~/.gemini/runtime/antigravity-delegation-mcp/opencode/`
    4. System `PATH`
    """
    managed_root = (
        Path(managed_dir).expanduser()
        if managed_dir is not None
        else default_managed_opencode_dir()
    )

    explicit = (configured or "").strip() or (os.environ.get("OPENCODE_BIN") or "").strip()
    if explicit:
        return explicit, is_path_inside_managed_dir(explicit, managed_root)

    stored = read_opencode_location(settings_file)
    if stored is not None and Path(stored.path).expanduser().is_file():
        resolved_stored = str(Path(stored.path).expanduser().resolve())
        return resolved_stored, is_path_inside_managed_dir(resolved_stored, managed_root)

    managed_bin = managed_binary_path(managed_root)
    if managed_bin.is_file():
        return str(managed_bin.resolve()), True

    if os.name == "nt":
        for candidate in ("opencode.exe", "opencode.cmd"):
            found = shutil.which(candidate)
            if not found:
                continue
            resolved = _resolve_windows_cmd_to_native(found) if candidate == "opencode.cmd" else found
            return resolved, is_path_inside_managed_dir(resolved, managed_root)

    found = shutil.which("opencode")
    if found and not (os.name == "nt" and found.lower().endswith(".ps1")):
        return found, is_path_inside_managed_dir(found, managed_root)

    return None


def _normalize_platform(system: str | None = None) -> str:
    raw = (system or sys.platform).lower()
    if raw.startswith("win"):
        return "windows"
    if raw == "darwin" or raw.startswith("mac"):
        return "darwin"
    if raw.startswith("linux"):
        return "linux"
    raise ValueError(f"Unsupported operating system for managed OpenCode: {raw!r}")


def _normalize_arch(machine: str | None = None) -> str:
    raw = (machine or platform.machine() or "").lower()
    if raw in {"amd64", "x86_64", "x64"}:
        return "x64"
    if raw in {"arm64", "aarch64"}:
        return "arm64"
    raise ValueError(f"Unsupported CPU architecture for managed OpenCode: {raw!r}")


def _is_musl_linux() -> bool:
    try:
        libc_name, _ = platform.libc_ver()
        if "musl" in libc_name.lower():
            return True
    except Exception:
        pass
    return Path("/etc/alpine-release").exists()


def resolve_npm_platform_package(
    *,
    system: str | None = None,
    machine: str | None = None,
    musl: bool | None = None,
) -> str:
    """Return the npm platform package name for `@opencode/cli`."""
    plat = _normalize_platform(system)
    arch = _normalize_arch(machine)
    if plat == "linux":
        use_musl = _is_musl_linux() if musl is None else bool(musl)
        suffix = "-musl" if use_musl else ""
        return f"@opencode/cli-linux-{arch}{suffix}"
    return f"@opencode/cli-{plat}-{arch}"


def _validate_https_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(f"Refusing non-HTTPS download URL: {url!r}")


def _default_fetch_json(url: str, *, timeout: float = 30.0) -> dict[str, Any]:
    _validate_https_url(url)
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": _USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    loaded = json.loads(raw)
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected JSON object from {url}")
    return loaded


def _default_fetch_bytes(url: str, *, timeout: float = 120.0) -> bytes:
    _validate_https_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def verify_npm_integrity(tarball_bytes: bytes, integrity: str | None) -> str:
    """Verify npm `dist.integrity` (SHA-512) and return hex SHA-512 digest."""
    digest_bytes = hashlib.sha512(tarball_bytes).digest()
    hex_digest = digest_bytes.hex()
    if not integrity or not isinstance(integrity, str):
        raise ValueError("Missing npm dist.integrity (sha512) metadata.")
    cleaned = integrity.strip()
    if not cleaned.startswith("sha512-"):
        raise ValueError(f"Unsupported integrity algorithm (expected sha512): {cleaned!r}")
    actual_sri = "sha512-" + base64.b64encode(digest_bytes).decode("ascii")
    if actual_sri != cleaned:
        raise ValueError(
            "Tarball sha512 integrity verification failed (digest mismatch)."
        )
    return hex_digest


def _extract_opencode_binary(
    tarball_bytes: bytes,
    *,
    binary_filename: str,
) -> bytes:
    """Extract the OpenCode executable payload safely from a `.tgz` npm tarball."""
    with tarfile.open(fileobj=io.BytesIO(tarball_bytes), mode="r:gz") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            normalized = Path(member.name.replace("\\", "/"))
            if ".." in normalized.parts or normalized.is_absolute():
                raise ValueError(f"Unsafe archive member path: {member.name!r}")
            if normalized.name.lower() == binary_filename.lower():
                extracted = archive.extractfile(member)
                if extracted is None:
                    continue
                return extracted.read()
    raise ValueError(f"Archive did not contain expected binary {binary_filename!r}.")


def install_managed_opencode(
    version: str,
    *,
    install_dir: Path | None = None,
    system: str | None = None,
    machine: str | None = None,
    musl: bool | None = None,
    fetch_json: Callable[[str], dict[str, Any]] | None = None,
    fetch_bytes: Callable[[str], bytes] | None = None,
    timeout: float = 60.0,
) -> ManagedRuntimeInfo:
    """Download, SHA-512 verify, and install the pinned OpenCode binary into `install_dir`."""
    cleaned_version = version.strip().lstrip("vV")
    if not cleaned_version:
        raise ValueError("Target OpenCode version must be non-empty.")

    plat = _normalize_platform(system)
    arch = _normalize_arch(machine)
    package_name = resolve_npm_platform_package(system=system, machine=machine, musl=musl)
    encoded_pkg = urllib.parse.quote(package_name, safe="@/")
    meta_url = f"{NPM_REGISTRY_BASE}/{encoded_pkg}/{urllib.parse.quote(cleaned_version, safe='')}"

    json_loader = fetch_json or (lambda url: _default_fetch_json(url, timeout=min(timeout, 30.0)))
    bytes_loader = fetch_bytes or (lambda url: _default_fetch_bytes(url, timeout=max(timeout, 120.0)))

    metadata = json_loader(meta_url)
    dist = metadata.get("dist")
    if not isinstance(dist, dict):
        raise ValueError(f"Registry metadata for {package_name}@{cleaned_version} missing dist object.")
    tarball_url = dist.get("tarball")
    if not isinstance(tarball_url, str) or not tarball_url.strip():
        raise ValueError(f"Registry metadata for {package_name}@{cleaned_version} missing tarball URL.")
    _validate_https_url(tarball_url)

    tarball_bytes = bytes_loader(tarball_url)
    sha512_hex = verify_npm_integrity(tarball_bytes, dist.get("integrity"))

    binary_filename = "opencode.exe" if plat == "windows" else "opencode"
    binary_bytes = _extract_opencode_binary(tarball_bytes, binary_filename=binary_filename)

    target_dir = (
        Path(install_dir).expanduser().resolve()
        if install_dir is not None
        else default_managed_opencode_dir().resolve()
    )
    bin_dir = target_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    target_bin = bin_dir / binary_filename

    fd, tmp_name = tempfile.mkstemp(prefix=".opencode-", suffix=".tmp", dir=str(bin_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(binary_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        if plat != "windows":
            mode = tmp_path.stat().st_mode
            tmp_path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.replace(tmp_path, target_bin)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise

    installed_at = datetime.now(timezone.utc).isoformat()
    resolved_version = str(metadata.get("version") or cleaned_version).strip().lstrip("vV")
    manifest = {
        "managed_by": MANAGED_RUNTIME_DIRNAME,
        "harness": "opencode",
        "package": package_name,
        "version": resolved_version,
        "binary_path": str(target_bin),
        "sha512": sha512_hex,
        "platform": plat,
        "arch": arch,
        "installed_at": installed_at,
    }
    manifest_path = target_dir / MANIFEST_FILENAME
    manifest_tmp = target_dir / f".{MANIFEST_FILENAME}.tmp"
    manifest_tmp.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    os.replace(manifest_tmp, manifest_path)

    return ManagedRuntimeInfo(
        harness="opencode",
        binary_path=str(target_bin),
        managed=True,
        version=resolved_version,
        install_dir=str(target_dir),
        sha512=sha512_hex,
        installed_at=installed_at,
    )


def probe_opencode_version(binary_path: str | Path, *, timeout: float = 15.0) -> str | None:
    """Run `[binary_path, '--version']` and return the extracted SemVer string or None."""
    from ..patcher.versions import extract_version

    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run([str(binary_path), "--version"], **kwargs)
    except Exception:
        return None
    if res.returncode != 0:
        return None
    output = f"{res.stdout or ''}\n{res.stderr or ''}"
    return extract_version(output)


__all__ = [
    "MANAGED_OPENCODE_SUBDIR",
    "MANAGED_RUNTIME_DIRNAME",
    "MANIFEST_FILENAME",
    "NPM_REGISTRY_BASE",
    "default_managed_opencode_dir",
    "detect_existing_opencode",
    "install_managed_opencode",
    "is_path_inside_managed_dir",
    "managed_binary_path",
    "probe_opencode_version",
    "resolve_npm_platform_package",
    "verify_npm_integrity",
]
