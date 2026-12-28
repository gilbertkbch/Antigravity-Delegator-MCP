"""Harness adapter package (OpenCode now; future Codex / Claude Code)."""

from __future__ import annotations

from .adapter import (
    CustomProviderSpec,
    HarnessAdapter,
    ManagedRuntimeInfo,
    ProviderConnectResult,
    ProviderInfo,
)

__all__ = [
    "CustomProviderSpec",
    "HarnessAdapter",
    "ManagedRuntimeInfo",
    "ProviderConnectResult",
    "ProviderInfo",
]
