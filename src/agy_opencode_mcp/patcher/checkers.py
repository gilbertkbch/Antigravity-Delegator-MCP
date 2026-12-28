"""Version checkers for the AGY MCP GitHub release and OpenCode npm package.

This module is part of the UI-agnostic patcher core and must never import
``tkinter`` or ``mcp``.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

import httpx

from .interfaces import (
    DEFAULT_MCP_GITHUB_REPO,
    DEFAULT_MCP_GITHUB_URL,
    ComponentId,
    ComponentVersionStatus,
    get_supported_opencode_version,
)
from .versions import (
    extract_version,
    should_update_to_supported_version,
    should_update_version,
)

MAX_RELEASE_NOTES_CHARS = 4000
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
_USER_AGENT = "agy-opencode-delegator-patcher"


def _is_https_url(url: str) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    if any(ch.isspace() or ord(ch) < 0x20 for ch in url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme.lower() == "https" and bool(parsed.netloc) and bool(parsed.hostname)


def truncate_release_notes(
    notes: Any, limit: int = MAX_RELEASE_NOTES_CHARS
) -> str | None:
    """Return stripped release notes truncated to at most ``limit`` characters."""

    if not isinstance(notes, str):
        return None
    text = notes.strip()
    if not text or limit <= 0:
        return None
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return text[: limit - 1].rstrip() + "…"


def _redact(text: str, token: str | None) -> str:
    if token:
        return text.replace(token, "[REDACTED]")
    return text


def _current_package_version() -> str | None:
    try:
        from .. import __version__ as package_version
    except Exception:
        package_version = None
    if isinstance(package_version, str) and package_version.strip():
        return package_version.strip()
    try:
        from importlib.metadata import version as _dist_version

        return _dist_version("agy-opencode-delegation-mcp")
    except Exception:
        return None


class _BaseChecker:
    def __init__(
        self,
        *,
        timeout: float = 10.0,
        client: Any | None = None,
    ) -> None:
        self._timeout = timeout
        self._client = client

    def _get(self, url: str, headers: dict[str, str]) -> Any:
        if not _is_https_url(url):
            raise ValueError("Refusing non-https URL")
        if self._client is not None:
            return self._client.get(url, headers=headers, timeout=self._timeout)
        return httpx.get(
            url,
            headers=headers,
            timeout=self._timeout,
            follow_redirects=True,
        )


class McpReleaseChecker(_BaseChecker):
    """Check the installed MCP package against the latest GitHub release."""

    def __init__(
        self,
        *,
        repo: str = DEFAULT_MCP_GITHUB_REPO,
        installed_version: str | None = None,
        token: str | None = None,
        timeout: float = 10.0,
        client: Any | None = None,
        api_base: str = "https://api.github.com",
    ) -> None:
        super().__init__(timeout=timeout, client=client)
        self.repo = repo
        self._installed_version = installed_version
        self._token = token
        self._api_base = api_base

    @property
    def component(self) -> ComponentId:
        return "mcp"

    def _token_value(self) -> str | None:
        if self._token is not None:
            cleaned = self._token.strip()
            return cleaned or None
        for name in ("GITHUB_TOKEN", "GH_TOKEN"):
            raw = os.environ.get(name)
            if raw is not None and raw.strip():
                return raw.strip()
        return None

    def _installed(self) -> str | None:
        if self._installed_version is not None:
            return self._installed_version
        return _current_package_version()

    def _status(
        self,
        installed: str | None,
        *,
        latest: str | None = None,
        source: str = "github_release",
        release_url: str | None = None,
        release_notes: str | None = None,
        asset_url: str | None = None,
        error: str | None = None,
    ) -> ComponentVersionStatus:
        return ComponentVersionStatus(
            component="mcp",
            installed_version=installed,
            latest_version=latest,
            update_available=should_update_version(installed, latest),
            source=source,
            release_url=release_url,
            release_notes=release_notes,
            asset_url=asset_url,
            error=error,
        )

    def check(self) -> ComponentVersionStatus:
        installed = self._installed()
        token = self._token_value()
        if not isinstance(self.repo, str) or not _REPO_RE.match(self.repo):
            return self._status(installed, error=f"Invalid GitHub repository: {self.repo!r}")
        base = self._api_base.rstrip("/")
        if not _is_https_url(base + "/"):
            return self._status(installed, error="GitHub API base URL must use https://")
        url = f"{base}/repos/{self.repo}/releases/latest"
        if not _is_https_url(url):
            return self._status(installed, error="GitHub API URL must use https://")
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": _USER_AGENT,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            response = self._get(url, headers)
        except Exception as exc:
            message = f"GitHub release check failed: {exc}"
            return self._status(installed, error=_redact(message, token))
        status_code = getattr(response, "status_code", 0)
        if status_code == 404:
            return self._status(installed, latest=None, error=None)
        if status_code < 200 or status_code >= 300:
            return self._status(
                installed,
                error=f"GitHub API returned HTTP {status_code}",
            )
        try:
            payload = response.json()
        except Exception as exc:
            return self._status(
                installed,
                error=_redact(f"Invalid GitHub API response: {exc}", token),
            )
        if not isinstance(payload, dict):
            return self._status(installed, error="GitHub API response was not a JSON object")
        raw_tag = payload.get("tag_name")
        if not isinstance(raw_tag, str) or not raw_tag.strip():
            raw_tag = payload.get("name")
        latest: str | None = None
        tag = ""
        if isinstance(raw_tag, str) and raw_tag.strip():
            tag = raw_tag.strip()
            latest = extract_version(tag) or tag
        release_url = payload.get("html_url")
        if not isinstance(release_url, str) or not _is_https_url(release_url):
            release_url = (
                f"{DEFAULT_MCP_GITHUB_URL}/releases/tag/{urllib.parse.quote(tag, safe='')}"
                if tag
                else None
            )
        notes = truncate_release_notes(payload.get("body"), MAX_RELEASE_NOTES_CHARS)
        asset_url: str | None = None
        assets = payload.get("assets")
        if isinstance(assets, list):
            for asset in assets:
                if not isinstance(asset, dict):
                    continue
                candidate = asset.get("browser_download_url")
                if isinstance(candidate, str) and _is_https_url(candidate):
                    asset_url = candidate
                    if candidate.lower().split("?")[0].endswith(".zip"):
                        break
        return self._status(
            installed,
            latest=latest,
            release_url=release_url,
            release_notes=notes,
            asset_url=asset_url,
            error=None,
        )


class OpenCodeReleaseChecker(_BaseChecker):
    """Check the installed OpenCode CLI against the pinned supported version.

    The supported version comes from the repository configuration (never from
    the npm registry), so this checker performs zero network/HTTP requests.
    """

    def __init__(
        self,
        *,
        opencode_bin: str | None = None,
        supported_version: str | None = None,
        repo_root: Path | None = None,
        registry_url: str | None = None,
        timeout: float = 10.0,
        client: Any | None = None,
        subprocess_runner: Any | None = None,
        install_timeout: float = 15.0,
    ) -> None:
        super().__init__(timeout=timeout, client=client)
        self._opencode_bin = opencode_bin
        self._supported_version = supported_version
        self._repo_root = Path(repo_root) if repo_root is not None else None
        # Kept for backward-compatible constructor signatures; unused because
        # OpenCode checks no longer query the npm registry.
        self._registry_url = registry_url
        self._runner = subprocess_runner
        self._install_timeout = install_timeout

    @property
    def component(self) -> ComponentId:
        return "opencode"

    def _resolve_binary(self) -> str:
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
        found = shutil.which("opencode")
        return found or "opencode"

    def _installed_version(self) -> str | None:
        binary = self._resolve_binary()
        runner = self._runner or subprocess.run
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": self._install_timeout,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            result = runner([binary, "--version"], **kwargs)
        except Exception:
            return None
        if getattr(result, "returncode", 1) != 0:
            return None
        output = f"{getattr(result, 'stdout', '') or ''}\n{getattr(result, 'stderr', '') or ''}"
        return extract_version(output)

    def _supported(self) -> str:
        raw = self._supported_version
        if raw is None or not str(raw).strip():
            raw = os.environ.get("DELEGATION_SUPPORTED_OPENCODE_VERSION")
        if raw is None or not str(raw).strip():
            raw = get_supported_opencode_version(self._repo_root)
        cleaned = str(raw).strip()
        if cleaned[:1] in ("v", "V"):
            cleaned = cleaned[1:]
        return cleaned

    def _status(
        self,
        installed: str | None,
        *,
        supported: str,
        error: str | None = None,
    ) -> ComponentVersionStatus:
        return ComponentVersionStatus(
            component="opencode",
            installed_version=installed,
            latest_version=supported,
            update_available=should_update_to_supported_version(installed, supported),
            source="supported_version",
            error=error,
        )

    def check(self) -> ComponentVersionStatus:
        supported = self._supported()
        installed = self._installed_version()
        if installed is None:
            return self._status(
                None,
                supported=supported,
                error=(
                    "Error detecting the installed OpenCode version. "
                    f"Please reinstall OpenCode (supported version v{supported}) and retry."
                ),
            )
        return self._status(installed, supported=supported, error=None)


__all__ = [
    "MAX_RELEASE_NOTES_CHARS",
    "McpReleaseChecker",
    "OpenCodeReleaseChecker",
    "truncate_release_notes",
]
