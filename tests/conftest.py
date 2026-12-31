"""Shared pytest fixtures for isolated test state."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_delegation_settings_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Point settings lookups at a per-test file instead of the real home directory."""
    monkeypatch.setenv(
        "DELEGATION_SETTINGS_FILE",
        str(tmp_path / "antigravity-delegation-mcp-settings.json"),
    )
