"""Locked seam interfaces and data models for harness adapters.

This module defines the narrow, transport-agnostic `HarnessAdapter` protocol
and its frozen dataclasses so OpenCode (and future Codex / Claude Code
adapters) live cleanly behind one stable seam.

Invariant: This module MUST NOT import `httpx`, `subprocess`, `tkinter`,
`mcp`, or OpenCode-specific daemon/HTTP modules.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class ManagedRuntimeInfo:
    """Metadata describing a detected or MCP-managed harness binary."""

    harness: str
    binary_path: str
    managed: bool
    version: str | None = None
    install_dir: str | None = None
    sha512: str | None = None
    installed_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness": self.harness,
            "binary_path": self.binary_path,
            "managed": self.managed,
            "version": self.version,
            "install_dir": self.install_dir,
            "sha512": self.sha512,
            "installed_at": self.installed_at,
        }


@runtime_checkable
class HarnessAdapter(Protocol):
    """Deep, harness-agnostic facade behind which OpenCode (and future Codex/Claude Code) live."""

    @property
    def name(self) -> str:
        """Canonical lowercase harness identifier (e.g. 'opencode', 'codex', 'claude_code')."""
        ...

    async def ensure_ready(self, directory: Path | None = None) -> Any:
        """Ensure the backing harness runtime/daemon is ready for `directory`."""
        ...

    async def list_models(
        self,
        *,
        provider: str | None = None,
        directory: Path | None = None,
    ) -> list[dict[str, Any]]:
        """List available models from the harness, optionally filtered by provider."""
        ...

    def daemon_status(self, directory: Path | None = None) -> list[Any]:
        """Return sanitized runtime status snapshots."""
        ...

    async def restart(self, directory: Path | None = None) -> Any:
        """Restart the harness backend for `directory`."""
        ...

    async def abort_session(
        self,
        session_id: str,
        *,
        directory: Path | None = None,
    ) -> bool:
        """Abort an active session on the harness."""
        ...

    async def close(self) -> None:
        """Release HTTP/transport resources."""
        ...

    async def stop_all(self) -> None:
        """Stop all managed harness child processes."""
        ...


__all__ = [
    "HarnessAdapter",
    "ManagedRuntimeInfo",
]
