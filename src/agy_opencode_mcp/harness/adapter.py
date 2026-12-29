"""Locked seam interfaces and data models for harness adapters.

This module defines the narrow, transport-agnostic `HarnessAdapter` protocol
and its frozen dataclasses so OpenCode (and future Codex / Claude Code
adapters) live cleanly behind one stable seam.

Invariant: This module MUST NOT import `httpx`, `subprocess`, `tkinter`,
`mcp`, or OpenCode-specific daemon/HTTP modules.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class ProviderInfo:
    """Sanitized metadata for one provider/integration exposed by a harness."""

    id: str
    name: str
    connected: bool = False
    auth_methods: tuple[str, ...] = ()
    models_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "connected": self.connected,
            "auth_methods": list(self.auth_methods),
            "models_count": self.models_count,
        }


@dataclass(frozen=True, slots=True)
class CustomProviderSpec:
    """Specification for registering a direct OpenAI-compatible API provider."""

    provider_id: str
    name: str
    base_url: str
    api_key: str
    model_ids: tuple[str, ...]
    package: str = "@ai-sdk/openai-compatible"


@dataclass(frozen=True, slots=True)
class ProviderConnectResult:
    """Outcome of connecting a direct API provider to a harness (never holds secrets)."""

    ok: bool
    provider_id: str
    provider_name: str = ""
    added_models: tuple[dict[str, Any], ...] = ()
    recommended_default: dict[str, str] | None = None
    ask_set_default: bool = False
    message: str = ""
    error: str | None = None
    auth_confirmed: bool | None = None
    validation: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "provider_id": self.provider_id,
            "provider_name": self.provider_name,
            "added_models": [dict(item) for item in self.added_models],
            "recommended_default": (
                dict(self.recommended_default)
                if self.recommended_default is not None
                else None
            ),
            "ask_set_default": self.ask_set_default,
            "message": self.message,
            "error": self.error,
            "auth_confirmed": self.auth_confirmed,
            "validation": dict(self.validation) if self.validation is not None else None,
        }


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

    async def list_providers(
        self,
        *,
        directory: Path | None = None,
    ) -> list[ProviderInfo]:
        """List available/connected providers/integrations without exposing secrets."""
        ...

    async def connect_provider_key(
        self,
        provider_id: str,
        api_key: str,
        *,
        label: str | None = None,
        directory: Path | None = None,
    ) -> ProviderConnectResult:
        """Register a built-in provider API key inside the harness and verify live models."""
        ...

    async def configure_custom_provider(
        self,
        spec: CustomProviderSpec,
        *,
        directory: Path | None = None,
    ) -> ProviderConnectResult:
        """Configure a custom OpenAI-compatible direct API provider inside the harness."""
        ...

    async def reload_config(self, *, directory: Path | None = None) -> bool:
        """Ask the harness to reload provider/model configuration."""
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
    "CustomProviderSpec",
    "HarnessAdapter",
    "ManagedRuntimeInfo",
    "ProviderConnectResult",
    "ProviderInfo",
]
