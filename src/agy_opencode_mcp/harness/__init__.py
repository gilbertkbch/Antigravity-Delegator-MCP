"""Harness adapter package (OpenCode now; future Codex / Claude Code)."""

from __future__ import annotations

from .adapter import (
    CustomProviderSpec,
    HarnessAdapter,
    ManagedRuntimeInfo,
    ProviderConnectResult,
    ProviderInfo,
)
from .cli_probe import (
    TEST_PROMPT,
    VALIDATION_NOTICE,
    AuthEntry,
    CliProbeError,
    CliResult,
    CliRunner,
    OpenCodeCliProbe,
    PromptTestResult,
    default_cli_runner,
)

__all__ = [
    "AuthEntry",
    "CliProbeError",
    "CliResult",
    "CliRunner",
    "CustomProviderSpec",
    "HarnessAdapter",
    "ManagedRuntimeInfo",
    "OpenCodeCliProbe",
    "PromptTestResult",
    "ProviderConnectResult",
    "ProviderInfo",
    "TEST_PROMPT",
    "VALIDATION_NOTICE",
    "default_cli_runner",
]
