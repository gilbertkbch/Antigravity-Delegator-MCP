"""Locked seam interfaces and data models for the AGY release & OpenCode patcher.

This module defines the narrow, UI-agnostic contract between:
- The patcher core (`PatcherService`, checkers, updaters), and
- Pluggable interaction adapters (Tk desktop window, CLI prompt, MCP Elicitation,
  auto-approve flags, or future UIs).

Invariant: This module MUST NOT import GUI toolkits (`tkinter`), MCP transport
classes, HTTP clients, or subprocess runners.
"""

from __future__ import annotations

from collections.abc import Awaitable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
import tomllib
from typing import Any, Literal, Protocol, runtime_checkable

DEFAULT_MCP_GITHUB_REPO = "gilbertkbch/Antigravity-Delegator-MCP"
DEFAULT_MCP_GITHUB_URL = "https://github.com/gilbertkbch/Antigravity-Delegator-MCP"
DEFAULT_OPENCODE_NPM_PACKAGE = "@opencode/cli"
DEFAULT_SUPPORTED_OPENCODE_VERSION = "2.6.7"
# Retained for backward-compatibility with callers importing this symbol.
DEFAULT_OPENCODE_REGISTRY_URL = "https://registry.npmjs.org/@opencode/cli/latest"


def get_supported_opencode_version(repo_root: Path | None = None) -> str:
    """Return the latest supported OpenCode version from ``pyproject.toml``.

    Reads ``[tool.agy_opencode_mcp].supported_opencode_version`` when a
    ``pyproject.toml`` is available (either under ``repo_root`` or the
    repository root containing this package) and normalizes any leading ``v``/``V``.
    Falls back to ``DEFAULT_SUPPORTED_OPENCODE_VERSION`` for wheel/installed builds.
    """
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(Path(repo_root) / "pyproject.toml")
    package_repo = Path(__file__).resolve().parents[3] / "pyproject.toml"
    if package_repo not in candidates:
        candidates.append(package_repo)

    for pyproject_path in candidates:
        if not pyproject_path.is_file():
            continue
        try:
            with pyproject_path.open("rb") as handle:
                data = tomllib.load(handle)
        except Exception:
            continue
        tool_cfg = data.get("tool")
        if not isinstance(tool_cfg, dict):
            continue
        pkg_cfg = tool_cfg.get("agy_opencode_mcp")
        if not isinstance(pkg_cfg, dict):
            continue
        raw = pkg_cfg.get("supported_opencode_version")
        if isinstance(raw, str) and raw.strip():
            return raw.strip().lstrip("vV")
    return DEFAULT_SUPPORTED_OPENCODE_VERSION

ComponentId = Literal["mcp", "opencode"]
ALL_COMPONENTS: tuple[ComponentId, ...] = ("mcp", "opencode")

PatchComponentStatus = Literal["updated", "up_to_date", "skipped", "failed", "dry_run"]
PatchOverallStatus = Literal[
    "updated",
    "up_to_date",
    "declined",
    "partial_failure",
    "failed",
    "dry_run",
]


@dataclass(frozen=True, slots=True)
class ComponentVersionStatus:
    """Version check result for a single patchable component."""

    component: ComponentId
    installed_version: str | None
    latest_version: str | None
    update_available: bool
    source: str
    release_url: str | None = None
    release_notes: str | None = None
    asset_url: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "component": self.component,
            "installed_version": self.installed_version,
            "latest_version": self.latest_version,
            "update_available": self.update_available,
            "source": self.source,
            "release_url": self.release_url,
            "release_notes": self.release_notes,
            "asset_url": self.asset_url,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class UpdatePlan:
    """Immutable snapshot of available updates presented to any ApprovalInteractor."""

    checked_at: str
    components: tuple[ComponentVersionStatus, ...]
    mcp_repo: str = DEFAULT_MCP_GITHUB_REPO
    repo_root: Path | None = None

    @property
    def updatable_components(self) -> tuple[ComponentId, ...]:
        """Return component IDs that currently have an update available."""
        return tuple(c.component for c in self.components if c.update_available)

    @property
    def has_updates(self) -> bool:
        """Return True when at least one component has an update available."""
        return any(c.update_available for c in self.components)

    def get(self, component: ComponentId) -> ComponentVersionStatus | None:
        """Look up status for a specific component, or None if not checked."""
        for item in self.components:
            if item.component == component:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_at": self.checked_at,
            "mcp_repo": self.mcp_repo,
            "repo_root": str(self.repo_root) if self.repo_root is not None else None,
            "has_updates": self.has_updates,
            "updatable_components": list(self.updatable_components),
            "components": [item.to_dict() for item in self.components],
        }


@dataclass(frozen=True, slots=True)
class ApprovalDecision:
    """User (or policy) approval returned by an ApprovalInteractor."""

    approved: bool
    selected_components: tuple[ComponentId, ...] = ()
    reason: str | None = None
    source: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "selected_components": list(self.selected_components),
            "reason": self.reason,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class ComponentPatchResult:
    """Outcome of applying (or skipping) an update for a single component."""

    component: ComponentId
    previous_version: str | None
    target_version: str | None
    new_version: str | None
    status: PatchComponentStatus
    steps: tuple[str, ...] = field(default_factory=tuple)
    restart_required: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "component": self.component,
            "previous_version": self.previous_version,
            "target_version": self.target_version,
            "new_version": self.new_version,
            "status": self.status,
            "steps": list(self.steps),
            "restart_required": self.restart_required,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class PatchRunResult:
    """Full structured result of one check -> approve -> apply patcher run."""

    plan: UpdatePlan
    decision: ApprovalDecision
    results: tuple[ComponentPatchResult, ...]
    overall_status: PatchOverallStatus

    @property
    def restart_required(self) -> bool:
        return any(item.restart_required for item in self.results)

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status,
            "restart_required": self.restart_required,
            "plan": self.plan.to_dict(),
            "decision": self.decision.to_dict(),
            "results": [item.to_dict() for item in self.results],
        }


@runtime_checkable
class PatchProgressObserver(Protocol):
    """Optional progress hook decoupled from any specific UI implementation."""

    def on_event(self, component: str, stage: str, message: str) -> None:
        """Receive a structured progress notification."""
        ...


@runtime_checkable
class ApprovalInteractor(Protocol):
    """Synchronous approval seam implemented by UI adapters (Tk window, CLI, etc.)."""

    def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
        """Present `plan` to the user and return their approval decision."""
        ...


@runtime_checkable
class AsyncApprovalInteractor(Protocol):
    """Async approval seam implemented by async adapters (e.g., MCP Elicitation)."""

    def request_approval(self, plan: UpdatePlan) -> Awaitable[ApprovalDecision]:
        """Present `plan` asynchronously and return the user's approval decision."""
        ...


@runtime_checkable
class VersionChecker(Protocol):
    """Checks installed vs. latest release version for one component."""

    @property
    def component(self) -> ComponentId:
        ...

    def check(self) -> ComponentVersionStatus:
        ...


@runtime_checkable
class ComponentUpdater(Protocol):
    """Executes an approved update for one component."""

    @property
    def component(self) -> ComponentId:
        ...

    def apply(
        self,
        status: ComponentVersionStatus,
        *,
        dry_run: bool = False,
        observer: PatchProgressObserver | None = None,
    ) -> ComponentPatchResult:
        ...


@runtime_checkable
class PatcherFacade(Protocol):
    """Single-entry deep facade for checking and applying component updates."""

    def check_for_updates(
        self,
        components: Sequence[ComponentId] = ALL_COMPONENTS,
    ) -> UpdatePlan:
        ...

    def apply_plan(
        self,
        plan: UpdatePlan,
        selected_components: Sequence[ComponentId],
        *,
        dry_run: bool = False,
        observer: PatchProgressObserver | None = None,
    ) -> tuple[ComponentPatchResult, ...]:
        ...

    def run(
        self,
        interactor: ApprovalInteractor,
        *,
        components: Sequence[ComponentId] = ALL_COMPONENTS,
        dry_run: bool = False,
        force_prompt: bool = False,
        observer: PatchProgressObserver | None = None,
    ) -> PatchRunResult:
        ...

    async def arun(
        self,
        interactor: ApprovalInteractor | AsyncApprovalInteractor,
        *,
        components: Sequence[ComponentId] = ALL_COMPONENTS,
        dry_run: bool = False,
        force_prompt: bool = False,
        observer: PatchProgressObserver | None = None,
    ) -> PatchRunResult:
        ...
