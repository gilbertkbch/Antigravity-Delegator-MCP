"""Component updaters for the AGY MCP package and the OpenCode CLI.

Safety invariants:
- Never call ``subprocess.run`` with ``shell=True``; always pass argument lists.
- Validate all download/API URLs are ``https://``; archive downloads are
  restricted to GitHub hosts.
- Guard archive extraction against path traversal and links.
- Refuse dirty Git working trees without modifying or stashing user work.
- Never log GitHub tokens.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.parse
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx

from .. import state
from .interfaces import (
    DEFAULT_MCP_GITHUB_REPO,
    DEFAULT_MCP_GITHUB_URL,
    ComponentId,
    ComponentPatchResult,
    ComponentVersionStatus,
    PatchProgressObserver,
)
from .versions import extract_version, should_update_version

ARCHIVE_ALLOWED_HOSTS = frozenset({"github.com", "api.github.com", "codeload.github.com"})
_USER_AGENT = "agy-opencode-delegator-patcher"
_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
_INIT_VERSION_RE = re.compile(r"""__version__\s*=\s*["']([^"']+)["']""")
_PYPROJECT_VERSION_RE = re.compile(r"""(?m)^version\s*=\s*["']([^"']+)["']""")


def validate_https_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] | None = None,
) -> str:
    """Validate and return a strictly ``https://`` URL, optionally host-restricted."""

    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty string")
    stripped = url.strip()
    if any(ch.isspace() or ord(ch) < 0x20 for ch in stripped):
        raise ValueError("URL must not contain whitespace or control characters")
    parsed = urllib.parse.urlsplit(stripped)
    if parsed.scheme.lower() != "https" or not parsed.netloc or not parsed.hostname:
        raise ValueError("URL must use https:// with a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not contain credentials")
    host = parsed.hostname.lower()
    if allowed_hosts is not None and host not in allowed_hosts:
        raise ValueError(f"URL host {host!r} is not allowed for downloads")
    return stripped


def _notify(
    observer: PatchProgressObserver | None,
    component: str,
    stage: str,
    message: str,
) -> None:
    if observer is None:
        return
    try:
        observer.on_event(component, stage, message)
    except Exception:
        pass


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


def _strip_ansi(text: Any) -> str:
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


def _sanitize_proc_output(text: Any) -> str:
    """Strip ANSI/spinner noise, collapse redraw frames, and keep meaningful lines."""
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
        sanitized = "\n".join(meaningful)
    else:
        sanitized = lines[-1][0] if lines else ""
    return sanitized


def _proc_output(result: Any, limit: int = 600) -> str:
    stdout = getattr(result, "stdout", "") or ""
    stderr = getattr(result, "stderr", "") or ""
    clean_stderr = _sanitize_proc_output(stderr)
    clean_stdout = _sanitize_proc_output(stdout)
    if clean_stderr and not _is_spinner_only(clean_stderr):
        text = clean_stderr
    elif clean_stdout and not _is_spinner_only(clean_stdout):
        text = clean_stdout
    else:
        text = clean_stderr or clean_stdout
    if limit > 0 and len(text) > limit:
        return "…" + text[-limit:]
    return text


def _opencode_lock_hint(output: str) -> str:
    lowered = output.lower()
    lock_markers = (
        "ebusy",
        "eperm",
        "locked",
        "access is denied",
        "being used by another process",
    )
    if os.name == "nt" or any(marker in lowered for marker in lock_markers):
        return (
            " Stop any running OpenCode processes (such as `opencode serve --service` "
            "or an active MCP session), then retry."
        )
    return ""


def _run_command(
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout: float = 300.0,
) -> subprocess.CompletedProcess[str]:
    if not command or not all(isinstance(part, str) for part in command):
        raise ValueError("Command must be a non-empty list of strings")
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(list(command), **kwargs)


def download_archive(
    url: str,
    destination: Path,
    *,
    timeout: float = 120.0,
) -> Path:
    """Download a GitHub release archive to ``destination`` over HTTPS."""

    safe_url = validate_https_url(url, allowed_hosts=ARCHIVE_ALLOWED_HOSTS)
    dest = Path(destination)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with httpx.stream(
        "GET",
        safe_url,
        follow_redirects=True,
        timeout=timeout,
        headers={"User-Agent": _USER_AGENT},
    ) as response:
        response.raise_for_status()
        final_url = str(getattr(response, "url", safe_url))
        validate_https_url(final_url, allowed_hosts=ARCHIVE_ALLOWED_HOSTS)
        with dest.open("wb") as handle:
            for chunk in response.iter_bytes():
                if chunk:
                    handle.write(chunk)
    return dest


def _safe_member_target(base: Path, member_name: str) -> Path:
    normalized = member_name.replace("\\", "/")
    if not normalized or normalized.startswith("/"):
        raise ValueError(f"Unsafe archive member path: {member_name!r}")
    if re.match(r"^[A-Za-z]:", normalized):
        raise ValueError(f"Unsafe archive member path: {member_name!r}")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise ValueError(f"Unsafe archive member path: {member_name!r}")
    base_resolved = base.resolve()
    target = (base_resolved / Path(*parts)).resolve()
    if target != base_resolved and not target.is_relative_to(base_resolved):
        raise ValueError(f"Unsafe archive member path: {member_name!r}")
    return target


def safe_extract_archive(archive_path: Path, destination: Path) -> Path:
    """Safely extract a zip/tar archive into ``destination``.

    Returns the effective extracted root (single top-level directory when the
    archive wraps everything in one). Raises ``ValueError`` on traversal,
    absolute paths, links, or unsupported formats.
    """

    archive = Path(archive_path)
    dest = Path(destination)
    dest.mkdir(parents=True, exist_ok=True)
    lowered = archive.name.lower()
    if lowered.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                _safe_member_target(dest, info.filename)
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    raise ValueError(f"Archive contains a symbolic link: {info.filename!r}")
            zf.extractall(dest)
    elif lowered.endswith((".tar", ".tar.gz", ".tgz")):
        with tarfile.open(archive, "r:*") as tf:
            for member in tf.getmembers():
                _safe_member_target(dest, member.name)
                if not (member.isfile() or member.isdir()):
                    raise ValueError(
                        f"Archive contains an unsupported member: {member.name!r}"
                    )
            tf.extractall(dest)
    else:
        raise ValueError("Unsupported archive format")
    entries = list(dest.iterdir())
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return dest


def _copy_staged_tree(source: Path, destination: Path) -> None:
    """Copy staged update files over ``destination`` while preserving ``.venv``/``.git``."""

    destination.mkdir(parents=True, exist_ok=True)

    def _ignore(directory: str, names: list[str]) -> set[str]:
        ignored = {".venv", ".git"} & set(names)
        return ignored

    for item in source.iterdir():
        if item.name in {".venv", ".git"}:
            continue
        target = destination / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True, ignore=_ignore)
        else:
            shutil.copy2(item, target)


def _detect_repo_version(root: Path) -> str | None:
    for rel in ("src/agy_opencode_mcp/__init__.py", "agy_opencode_mcp/__init__.py"):
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except OSError:
            continue
        match = _INIT_VERSION_RE.search(text)
        if match:
            value = extract_version(match.group(1)) or match.group(1).strip()
            if value:
                return value
    try:
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return None
    match = _PYPROJECT_VERSION_RE.search(text)
    if match:
        return extract_version(match.group(1)) or match.group(1).strip()
    return None


def _is_git_checkout(root: Path) -> bool:
    return (root / ".git").exists()


_WHEEL_INSTALL_GUIDANCE = (
    "This installation appears to be a wheel/non-checkout install. Upgrade via "
    "`pipx upgrade agy-opencode-delegation-mcp` (or "
    "`uv tool upgrade agy-opencode-delegation-mcp`), then rerun "
    "`agy-opencode setup --force`."
)


def _is_wheel_install(
    root: Path,
    *,
    explicit_repo_root: bool,
    package_file: Path | None = None,
) -> bool:
    """Detect wheel / site-packages installs before downloading or extracting archives."""
    if (
        (root / ".git").exists()
        or (root / "scripts" / "setup.py").is_file()
        or (root / "pyproject.toml").is_file()
    ):
        return False
    if root.name.lower() in {"site-packages", "dist-packages"}:
        return True
    if (root / "site-packages").is_dir() or (root / "dist-packages").is_dir():
        return True
    if not explicit_repo_root:
        try:
            pkg_parts = {
                part.lower()
                for part in Path(package_file or __file__).resolve().parts
            }
        except OSError:
            pkg_parts = {part.lower() for part in Path(package_file or __file__).parts}
        if "site-packages" in pkg_parts or "dist-packages" in pkg_parts:
            return True
    return False


def _python_is_inside_repo_venv(python_bin: str, root: Path) -> bool:
    """True only when ``python_bin`` resides inside ``root / '.venv'``."""
    try:
        # Resolve the parent directory (not the binary symlink itself) so POSIX
        # venv interpreters symlinked to system Python still match `root/.venv`.
        python_parent = Path(python_bin).expanduser().parent.resolve()
        venv_root = (Path(root) / ".venv").resolve()
        return python_parent.is_relative_to(venv_root)
    except (OSError, ValueError):
        return False


class McpUpdater:
    """Update the AGY MCP repository via Git fast-forward or a safe archive."""

    def __init__(
        self,
        *,
        repo_root: Path | None = None,
        repo: str = DEFAULT_MCP_GITHUB_REPO,
        github_url: str = DEFAULT_MCP_GITHUB_URL,
        python_bin: str | None = None,
        setup_timeout: float = 900.0,
        download_fn: Callable[[str, Path], Path] | None = None,
        archive_url: str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).expanduser() if repo_root is not None else None
        self.repo = repo
        self.github_url = github_url
        self._python_bin = python_bin
        self._setup_timeout = setup_timeout
        self._download_fn = download_fn
        self._archive_url = archive_url

    @property
    def component(self) -> ComponentId:
        return "mcp"

    def _resolve_repo_root(self) -> Path:
        if self.repo_root is not None:
            return Path(self.repo_root)
        env_root = os.environ.get("DELEGATION_REPO_ROOT")
        if env_root and env_root.strip():
            return Path(env_root.strip()).expanduser()
        return Path(__file__).resolve().parents[3]

    def _failed(
        self,
        status: ComponentVersionStatus,
        target: str | None,
        steps: list[str],
        error: str,
    ) -> ComponentPatchResult:
        return ComponentPatchResult(
            component="mcp",
            previous_version=status.installed_version,
            target_version=target,
            new_version=status.installed_version,
            status="failed",
            steps=tuple(steps),
            restart_required=False,
            error=error,
        )

    def apply(
        self,
        status: ComponentVersionStatus,
        *,
        dry_run: bool = False,
        observer: PatchProgressObserver | None = None,
    ) -> ComponentPatchResult:
        previous = status.installed_version
        raw_target = status.latest_version
        target = str(raw_target).strip() if raw_target is not None else None
        root = self._resolve_repo_root()
        explicit_repo_root = self.repo_root is not None or bool(
            (os.environ.get("DELEGATION_REPO_ROOT") or "").strip()
        )
        if _is_wheel_install(root, explicit_repo_root=explicit_repo_root):
            if dry_run:
                _notify(
                    observer,
                    "mcp",
                    "dry_run",
                    "Wheel install detected; upgrade externally via pipx/uv tool.",
                )
                return ComponentPatchResult(
                    component="mcp",
                    previous_version=previous,
                    target_version=target,
                    new_version=previous,
                    status="dry_run",
                    steps=("dry_run", "wheel_install_external_upgrade"),
                    restart_required=False,
                )
            return self._failed(
                status,
                target,
                ["wheel_install"],
                _WHEEL_INSTALL_GUIDANCE,
            )
        if dry_run:
            steps = ["dry_run"]
            steps.append(
                "would_update_git" if _is_git_checkout(root) else "would_use_archive_fallback"
            )
            if target:
                steps.append(f"would_update_to:{target}")
            _notify(observer, "mcp", "dry_run", f"Would update MCP to {target or 'unknown'}")
            return ComponentPatchResult(
                component="mcp",
                previous_version=previous,
                target_version=target,
                new_version=previous,
                status="dry_run",
                steps=tuple(steps),
                restart_required=False,
            )
        if not target:
            return self._failed(status, target, ["no_target"], "No target version available")
        if not _TARGET_RE.match(target):
            return self._failed(
                status,
                target,
                ["invalid_target"],
                f"Invalid target version or tag: {target!r}",
            )
        try:
            if _is_git_checkout(root):
                result = self._apply_git(root, status, target, observer)
            else:
                result = self._apply_archive(root, status, target, observer)
            if result.status == "updated":
                _notify(observer, "mcp", "done", f"MCP updated to {result.new_version}")
            return result
        except Exception as exc:
            _notify(observer, "mcp", "error", str(exc))
            return self._failed(status, target, ["exception"], f"MCP update failed: {exc}")

    def _apply_git(
        self,
        root: Path,
        status: ComponentVersionStatus,
        target: str,
        observer: PatchProgressObserver | None,
    ) -> ComponentPatchResult:
        steps: list[str] = ["git_checkout"]
        _notify(observer, "mcp", "check", "Checking git working tree")
        status_res = _run_command(["git", "status", "--porcelain"], cwd=root, timeout=30.0)
        if status_res.returncode != 0:
            return self._failed(
                status,
                target,
                steps + ["git_status_failed"],
                f"git status failed: {_proc_output(status_res) or status_res.returncode}",
            )
        if (status_res.stdout or "").strip():
            _notify(observer, "mcp", "dirty", "Working tree has uncommitted changes")
            return self._failed(
                status,
                target,
                steps + ["dirty_worktree"],
                "Refusing to update MCP: git working tree has uncommitted changes; "
                "commit or clean them and retry.",
            )
        steps.append("clean_worktree")
        _notify(observer, "mcp", "fetch", "Fetching tags from origin")
        fetch_res = _run_command(
            ["git", "fetch", "--tags", "--prune", "origin"],
            cwd=root,
            timeout=120.0,
        )
        if fetch_res.returncode != 0:
            return self._failed(
                status,
                target,
                steps + ["git_fetch_failed"],
                f"git fetch failed: {_proc_output(fetch_res) or fetch_res.returncode}",
            )
        steps.append("git_fetch")
        candidates = (
            [target, target[1:]] if target.lower().startswith("v") else [f"v{target}", target]
        )
        chosen_ref: str | None = None
        for candidate in candidates:
            if not candidate:
                continue
            check = _run_command(
                ["git", "rev-parse", "--verify", "--quiet", f"refs/tags/{candidate}^{{commit}}"],
                cwd=root,
                timeout=30.0,
            )
            if check.returncode == 0:
                chosen_ref = candidate
                break
        if chosen_ref is None:
            check = _run_command(
                ["git", "rev-parse", "--verify", "--quiet", f"{target}^{{commit}}"],
                cwd=root,
                timeout=30.0,
            )
            if check.returncode == 0:
                chosen_ref = target
        if chosen_ref is None:
            return self._failed(
                status,
                target,
                steps + ["tag_not_found"],
                f"Release tag or commit not found after fetch: {target}",
            )
        steps.append(f"resolved:{chosen_ref}")
        _notify(observer, "mcp", "checkout", f"Fast-forwarding to {chosen_ref}")
        merge_res = _run_command(
            ["git", "merge", "--ff-only", "--no-edit", chosen_ref],
            cwd=root,
            timeout=120.0,
        )
        if merge_res.returncode == 0:
            steps.append(f"git_ff:{chosen_ref}")
        else:
            checkout_res = _run_command(
                ["git", "checkout", "--detach", chosen_ref],
                cwd=root,
                timeout=120.0,
            )
            if checkout_res.returncode != 0:
                return self._failed(
                    status,
                    target,
                    steps + ["git_checkout_failed"],
                    "git checkout failed: "
                    + (_proc_output(checkout_res) or str(checkout_res.returncode)),
                )
            steps.append(f"git_checkout:{chosen_ref}")
        return self._run_setup(root, status, target, steps, observer)

    def _archive_download_url(
        self,
        root: Path,
        status: ComponentVersionStatus,
        target: str,
    ) -> str:
        if self._archive_url:
            return self._archive_url
        if status.asset_url:
            return status.asset_url
        tag = target
        if status.release_url:
            parsed = urllib.parse.urlsplit(status.release_url)
            if parsed.hostname and parsed.hostname.lower() in ARCHIVE_ALLOWED_HOSTS:
                candidate = parsed.path.rstrip("/").rsplit("/", 1)[-1]
                if candidate:
                    tag = candidate
        if not tag.lower().startswith("v"):
            tag = f"v{tag}"
        return f"{self.github_url.rstrip('/')}/archive/refs/tags/{urllib.parse.quote(tag, safe='')}.zip"

    def _apply_archive(
        self,
        root: Path,
        status: ComponentVersionStatus,
        target: str,
        observer: PatchProgressObserver | None,
    ) -> ComponentPatchResult:
        steps: list[str] = ["archive_fallback"]
        url = self._archive_download_url(root, status, target)
        try:
            safe_url = validate_https_url(url, allowed_hosts=ARCHIVE_ALLOWED_HOSTS)
        except ValueError as exc:
            return self._failed(status, target, steps + ["invalid_url"], str(exc))
        downloader = self._download_fn or download_archive
        with tempfile.TemporaryDirectory(prefix="agy-mcp-update-") as temp_name:
            temp_root = Path(temp_name)
            archive_path = temp_root / "release.zip"
            _notify(observer, "mcp", "download", f"Downloading {safe_url}")
            try:
                downloader(safe_url, archive_path)
            except Exception as exc:
                return self._failed(
                    status,
                    target,
                    steps + ["download_failed"],
                    f"Archive download failed: {exc}",
                )
            steps.append("downloaded")
            stage_dir = temp_root / "stage"
            try:
                source_root = safe_extract_archive(archive_path, stage_dir)
            except Exception as exc:
                return self._failed(
                    status,
                    target,
                    steps + ["extract_failed"],
                    f"Archive extraction failed: {exc}",
                )
            steps.append("extracted")
            _notify(observer, "mcp", "stage", "Staging extracted files")
            try:
                _copy_staged_tree(source_root, root)
            except Exception as exc:
                return self._failed(
                    status,
                    target,
                    steps + ["stage_failed"],
                    f"Staging update files failed: {exc}",
                )
            steps.append("staged")
            return self._run_setup(root, status, target, steps, observer)

    def _run_setup(
        self,
        root: Path,
        status: ComponentVersionStatus,
        target: str,
        steps: list[str],
        observer: PatchProgressObserver | None,
    ) -> ComponentPatchResult:
        setup_script = root / "scripts" / "setup.py"
        if not setup_script.is_file():
            return self._failed(
                status,
                target,
                steps + ["setup_missing"],
                (
                    f"Setup script not found: {setup_script}. This installation appears "
                    "to be a wheel/non-checkout install. Upgrade via "
                    "`pipx upgrade agy-opencode-delegation-mcp` (or "
                    "`uv tool upgrade agy-opencode-delegation-mcp`), then rerun "
                    "`agy-opencode setup --force`."
                ),
            )
        python_bin = self._python_bin or sys.executable
        setup_args = ["--force"]
        if _python_is_inside_repo_venv(python_bin, root):
            setup_args.append("--editable")
        setup_label = "scripts/setup.py " + " ".join(setup_args)
        _notify(observer, "mcp", "setup", f"Running {setup_label}")
        try:
            setup_res = _run_command(
                [python_bin, str(setup_script), *setup_args],
                cwd=root,
                timeout=self._setup_timeout,
            )
        except Exception as exc:
            return self._failed(
                status,
                target,
                steps + ["setup_failed"],
                f"{setup_label} failed: {exc}",
            )
        if setup_res.returncode != 0:
            return self._failed(
                status,
                target,
                steps + ["setup_failed"],
                f"{setup_label} failed: "
                + (_proc_output(setup_res) or str(setup_res.returncode)),
            )
        steps.append("setup_complete")
        new_version = _detect_repo_version(root) or target
        return ComponentPatchResult(
            component="mcp",
            previous_version=status.installed_version,
            target_version=target,
            new_version=new_version,
            status="updated",
            steps=tuple(steps),
            restart_required=True,
        )


class OpenCodeUpdater:
    """Update the OpenCode CLI after draining repo-owned serve daemons."""

    def __init__(
        self,
        *,
        opencode_bin: str | None = None,
        npm_bin: str | None = None,
        drain_callback: Callable[[], Any] | None = None,
        runtime_dirs: Sequence[Path] | None = None,
        terminate_fn: Callable[[int], None] | None = None,
        is_alive_fn: Callable[[int], bool] | None = None,
        command_timeout: float = 300.0,
        verify_timeout: float = 60.0,
    ) -> None:
        self._opencode_bin = opencode_bin
        # Retained for signature compatibility; updates never invoke npm.
        self._npm_bin = npm_bin
        self._drain_callback = drain_callback
        if runtime_dirs is None:
            self._runtime_dirs = (
                state.default_runtime_dir(),
                *state.legacy_runtime_dirs(),
            )
        else:
            self._runtime_dirs = tuple(Path(item) for item in runtime_dirs)
        self._terminate_fn = terminate_fn
        self._is_alive_fn = is_alive_fn
        self._command_timeout = command_timeout
        self._verify_timeout = verify_timeout

    @property
    def component(self) -> ComponentId:
        return "opencode"

    def _resolve_opencode_bin(self) -> str:
        if self._opencode_bin and self._opencode_bin.strip():
            return self._opencode_bin.strip()
        env_bin = os.environ.get("OPENCODE_BIN")
        if env_bin and env_bin.strip():
            return env_bin.strip()
        from ..harness.runtime import managed_binary_path
        from ..settings import read_opencode_location

        stored = read_opencode_location()
        if stored is not None and Path(stored.path).expanduser().is_file():
            return str(Path(stored.path).expanduser().resolve())
        managed_bin = managed_binary_path()
        if managed_bin.is_file():
            return str(managed_bin.resolve())
        if os.name == "nt":
            for candidate in ("opencode.exe", "opencode.cmd", "opencode"):
                found = shutil.which(candidate)
                if found:
                    return found
        return shutil.which("opencode") or "opencode"

    @staticmethod
    def _await_sync(awaitable: Any) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(awaitable)
        box: dict[str, Any] = {}

        def runner() -> None:
            try:
                box["value"] = asyncio.run(awaitable)
            except BaseException as exc:  # pragma: no cover - surfaced to caller
                box["error"] = exc

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        thread.join()
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def _drain_daemons(self, observer: PatchProgressObserver | None) -> list[str]:
        steps: list[str] = []
        callback = self._drain_callback
        if callback is not None:
            outcome = callback()
            if inspect.isawaitable(outcome):
                self._await_sync(outcome)
            steps.append("drain_callback")
        alive_fn = self._is_alive_fn or state.is_opencode_pid_alive
        terminate_fn = self._terminate_fn or state.terminate_pid
        terminated = 0
        for runtime_dir in self._runtime_dirs:
            try:
                manifests = state.list_owner_manifests(runtime_dir)
            except OSError:
                continue
            for manifest_path, manifest in manifests:
                for daemon in manifest.daemons:
                    pid = daemon.opencode_pid
                    if pid <= 0 or pid == os.getpid():
                        continue
                    try:
                        alive = bool(alive_fn(pid))
                    except Exception:
                        alive = False
                    if alive:
                        try:
                            terminate_fn(pid)
                            terminated += 1
                        except Exception:
                            pass
                with contextlib.suppress(OSError):
                    manifest_path.unlink()
        if terminated:
            steps.append(f"terminated_daemons:{terminated}")
        else:
            steps.append("no_active_daemons")
        _notify(observer, "opencode", "drain", f"Drained {terminated} daemon(s)")
        return steps

    def _failed(
        self,
        status: ComponentVersionStatus,
        target: str | None,
        steps: list[str],
        error: str,
    ) -> ComponentPatchResult:
        return ComponentPatchResult(
            component="opencode",
            previous_version=status.installed_version,
            target_version=target,
            new_version=status.installed_version,
            status="failed",
            steps=tuple(steps),
            restart_required=False,
            error=error,
        )

    def apply(
        self,
        status: ComponentVersionStatus,
        *,
        dry_run: bool = False,
        observer: PatchProgressObserver | None = None,
    ) -> ComponentPatchResult:
        previous = status.installed_version
        raw_target = status.latest_version
        target = str(raw_target).strip() if raw_target is not None else None
        if dry_run:
            steps = ["dry_run", "would_drain_daemons"]
            if target:
                steps.append(f"would_upgrade:{target}")
            _notify(
                observer,
                "opencode",
                "dry_run",
                f"Would update OpenCode to {target or 'unknown'}",
            )
            return ComponentPatchResult(
                component="opencode",
                previous_version=previous,
                target_version=target,
                new_version=previous,
                status="dry_run",
                steps=tuple(steps),
                restart_required=False,
            )
        if not target:
            return self._failed(status, target, ["no_target"], "No target version available")
        if not _TARGET_RE.match(target):
            return self._failed(
                status,
                target,
                ["invalid_target"],
                f"Invalid target version: {target!r}",
            )
        steps: list[str] = []
        _notify(observer, "opencode", "drain", "Draining active OpenCode daemons")
        try:
            steps.extend(self._drain_daemons(observer))
        except Exception as exc:
            return self._failed(
                status,
                target,
                steps + ["drain_failed"],
                f"Failed to drain OpenCode daemons: {exc}",
            )
        opencode_bin = self._resolve_opencode_bin()
        from ..harness.runtime import (
            default_managed_opencode_dir,
            install_managed_opencode,
            is_path_inside_managed_dir,
        )
        from ..settings import save_opencode_location

        is_managed_bin = is_path_inside_managed_dir(opencode_bin)
        _notify(observer, "opencode", "upgrade", f"Upgrading OpenCode to {target}")
        if is_managed_bin:
            try:
                runtime_info = install_managed_opencode(
                    version=target,
                    install_dir=default_managed_opencode_dir(),
                )
                opencode_bin = runtime_info.binary_path
                steps.append(f"managed_opencode_install:{target}")
            except Exception as exc:
                return self._failed(
                    status,
                    target,
                    steps + [f"managed_opencode_install_failed:{type(exc).__name__}"],
                    f"Managed OpenCode update to {target} failed: {exc}",
                )
        else:
            try:
                upgrade_res = _run_command(
                    [opencode_bin, "upgrade", target],
                    timeout=self._command_timeout,
                )
            except Exception as exc:
                return self._failed(
                    status,
                    target,
                    steps + [f"opencode_upgrade_failed:{type(exc).__name__}"],
                    f"OpenCode upgrade to {target} could not run: {exc}. "
                    f"Run `opencode upgrade {target}` manually and retry.",
                )
            if upgrade_res.returncode != 0:
                detail = _proc_output(upgrade_res) or str(upgrade_res.returncode)
                raw_output = (
                    f"{getattr(upgrade_res, 'stdout', '') or ''}\n"
                    f"{getattr(upgrade_res, 'stderr', '') or ''}"
                )
                hint = _opencode_lock_hint(raw_output)
                return self._failed(
                    status,
                    target,
                    steps + [f"opencode_upgrade_failed:{upgrade_res.returncode}"],
                    f"OpenCode upgrade to {target} failed (exit {upgrade_res.returncode}): "
                    f"{detail}.{hint} Run `opencode upgrade {target}` manually and retry.",
                )
            steps.append(f"opencode_upgrade:{target}")
        _notify(observer, "opencode", "verify", "Verifying OpenCode version")
        detected: str | None = None
        try:
            verify_res = _run_command(
                [opencode_bin, "--version"],
                timeout=self._verify_timeout,
            )
            if verify_res.returncode == 0:
                output = (
                    f"{verify_res.stdout or ''}\n{verify_res.stderr or ''}"
                )
                detected = extract_version(output)
            else:
                steps.append(f"version_check_failed:{verify_res.returncode}")
        except Exception as exc:
            steps.append(f"version_check_failed:{type(exc).__name__}")
        if detected is not None:
            steps.append(f"verified_version:{detected}")
            if should_update_version(detected, target):
                return self._failed(
                    status,
                    target,
                    steps,
                    f"OpenCode version is still {detected} after update; expected {target}",
                )
            new_version = detected
        else:
            steps.append("version_check_unreadable")
            new_version = target
        with contextlib.suppress(Exception):
            if Path(opencode_bin).expanduser().is_file():
                save_opencode_location(
                    opencode_bin,
                    managed=is_managed_bin,
                    version=new_version,
                )
        result = ComponentPatchResult(
            component="opencode",
            previous_version=previous,
            target_version=target,
            new_version=new_version,
            status="updated",
            steps=tuple(steps),
            restart_required=False,
        )
        _notify(observer, "opencode", "done", f"OpenCode updated to {new_version}")
        return result


__all__ = [
    "ARCHIVE_ALLOWED_HOSTS",
    "McpUpdater",
    "OpenCodeUpdater",
    "download_archive",
    "safe_extract_archive",
    "validate_https_url",
]
