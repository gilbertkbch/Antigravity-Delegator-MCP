"""AGY release & OpenCode patcher package.

Core modules stay UI-agnostic; interaction adapters live under
:mod:`agy_opencode_mcp.patcher.interactions` and are imported lazily here so
importing the patcher core never pulls in GUI or MCP frameworks.
"""

from __future__ import annotations

from typing import Any

from .checkers import McpReleaseChecker, OpenCodeReleaseChecker
from .interfaces import (
    ALL_COMPONENTS,
    DEFAULT_MCP_GITHUB_REPO,
    DEFAULT_MCP_GITHUB_URL,
    DEFAULT_OPENCODE_NPM_PACKAGE,
    DEFAULT_OPENCODE_REGISTRY_URL,
    DEFAULT_SUPPORTED_OPENCODE_VERSION,
    ApprovalDecision,
    ApprovalInteractor,
    AsyncApprovalInteractor,
    ComponentId,
    ComponentPatchResult,
    ComponentVersionStatus,
    PatchOverallStatus,
    PatchProgressObserver,
    PatchRunResult,
    PatcherFacade,
    UpdatePlan,
    get_supported_opencode_version,
)
from .service import (
    PatcherService,
    create_default_patcher,
    default_update_cache_file,
    is_cache_stale,
    load_cached_update_plan,
    save_cached_update_plan,
)
from .updaters import McpUpdater, OpenCodeUpdater
from .versions import (
    SemVer,
    extract_version,
    parse_version,
    should_update_to_supported_version,
    should_update_version,
)

_INTERACTION_EXPORTS = {
    "AutoApproveInteractor": "auto",
    "CliApprovalInteractor": "cli",
    "TkApprovalWindow": "tk_window",
    "McpElicitationInteractor": "mcp_elicitation",
}


def __getattr__(name: str) -> Any:
    module_name = _INTERACTION_EXPORTS.get(name)
    if module_name is not None:
        from importlib import import_module

        module = import_module(f"{__name__}.interactions.{module_name}")
        return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ALL_COMPONENTS",
    "DEFAULT_MCP_GITHUB_REPO",
    "DEFAULT_MCP_GITHUB_URL",
    "DEFAULT_OPENCODE_NPM_PACKAGE",
    "DEFAULT_OPENCODE_REGISTRY_URL",
    "DEFAULT_SUPPORTED_OPENCODE_VERSION",
    "ApprovalDecision",
    "ApprovalInteractor",
    "AsyncApprovalInteractor",
    "AutoApproveInteractor",
    "CliApprovalInteractor",
    "ComponentId",
    "ComponentPatchResult",
    "ComponentVersionStatus",
    "McpElicitationInteractor",
    "McpReleaseChecker",
    "McpUpdater",
    "OpenCodeReleaseChecker",
    "OpenCodeUpdater",
    "PatchOverallStatus",
    "PatchProgressObserver",
    "PatchRunResult",
    "PatcherFacade",
    "PatcherService",
    "SemVer",
    "TkApprovalWindow",
    "UpdatePlan",
    "create_default_patcher",
    "default_update_cache_file",
    "extract_version",
    "get_supported_opencode_version",
    "is_cache_stale",
    "load_cached_update_plan",
    "parse_version",
    "save_cached_update_plan",
    "should_update_to_supported_version",
    "should_update_version",
]
