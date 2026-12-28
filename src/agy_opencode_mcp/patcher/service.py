"""Single-entry deep facade for checking and applying component updates.

This module is part of the UI-agnostic patcher core and must never import
``tkinter`` or ``mcp``.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .checkers import McpReleaseChecker, OpenCodeReleaseChecker
from .interfaces import (
    ALL_COMPONENTS,
    DEFAULT_MCP_GITHUB_REPO,
    ApprovalDecision,
    ApprovalInteractor,
    AsyncApprovalInteractor,
    ComponentId,
    ComponentPatchResult,
    ComponentUpdater,
    ComponentVersionStatus,
    PatchOverallStatus,
    PatchProgressObserver,
    PatchRunResult,
    PatcherFacade,
    UpdatePlan,
    VersionChecker,
)
from .updaters import McpUpdater, OpenCodeUpdater

CACHE_FILENAME = "antigravity-delegation-mcp-updates.json"


def default_update_cache_file() -> Path:
    """Return the default update-check cache path."""

    return Path.home() / ".gemini" / "config" / CACHE_FILENAME


def _atomic_write_text(path: Path, payload: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.01)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def save_cached_update_plan(
    plan: UpdatePlan, cache_file: Path | None = None
) -> Path:
    """Atomically persist an update plan to disk and return the written path."""

    target = Path(cache_file) if cache_file is not None else default_update_cache_file()
    payload = json.dumps(plan.to_dict(), indent=2, sort_keys=True) + "\n"
    _atomic_write_text(target, payload)
    return target


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def load_cached_update_plan(cache_file: Path | None = None) -> UpdatePlan | None:
    """Load a cached update plan, returning ``None`` when absent or malformed."""

    target = Path(cache_file) if cache_file is not None else default_update_cache_file()
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return None
    if not raw.strip():
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(payload, dict) and isinstance(payload.get("plan"), dict):
        payload = payload["plan"]
    if not isinstance(payload, dict):
        return None
    checked_at = payload.get("checked_at")
    components_raw = payload.get("components")
    if not isinstance(checked_at, str) or not checked_at.strip():
        return None
    if not isinstance(components_raw, list):
        return None
    components: list[ComponentVersionStatus] = []
    for item in components_raw:
        if not isinstance(item, dict):
            continue
        component = item.get("component")
        if component not in ALL_COMPONENTS:
            continue
        update_raw = item.get("update_available")
        source = _optional_str(item.get("source")) or "cache"
        components.append(
            ComponentVersionStatus(
                component=component,
                installed_version=_optional_str(item.get("installed_version")),
                latest_version=_optional_str(item.get("latest_version")),
                update_available=bool(update_raw) if isinstance(update_raw, bool) else False,
                source=source,
                release_url=_optional_str(item.get("release_url")),
                release_notes=_optional_str(item.get("release_notes")),
                asset_url=_optional_str(item.get("asset_url")),
                error=_optional_str(item.get("error")),
            )
        )
    repo = _optional_str(payload.get("mcp_repo")) or DEFAULT_MCP_GITHUB_REPO
    root_raw = _optional_str(payload.get("repo_root"))
    repo_root = Path(root_raw) if root_raw and root_raw.strip() else None
    return UpdatePlan(
        checked_at=checked_at.strip(),
        components=tuple(components),
        mcp_repo=repo,
        repo_root=repo_root,
    )


def is_cache_stale(
    cache: UpdatePlan | str | Path | None = None,
    *,
    max_age_s: float = 3600.0,
    max_age_seconds: float | None = None,
    now: datetime | None = None,
) -> bool:
    """Return True when a cached plan is missing, malformed, or older than TTL.

    ``cache`` may be an :class:`UpdatePlan`, a cache file path, an ISO timestamp,
    or ``None`` to inspect the default cache file.
    """

    ttl = max_age_seconds if max_age_seconds is not None else max_age_s
    checked_at: str | None = None
    if isinstance(cache, UpdatePlan):
        checked_at = cache.checked_at
    else:
        path: Path | None
        if cache is None:
            path = default_update_cache_file()
        elif isinstance(cache, Path):
            path = cache
        elif isinstance(cache, str):
            stripped = cache.strip()
            if (
                stripped.lower().endswith(".json")
                or "/" in stripped
                or "\\" in stripped
            ):
                path = Path(stripped)
            else:
                path = None
                checked_at = stripped
        else:
            return True
        if path is not None:
            loaded = load_cached_update_plan(path)
            if loaded is None:
                return True
            checked_at = loaded.checked_at
    if not checked_at:
        return True
    try:
        timestamp = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return True
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    age = (current - timestamp).total_seconds()
    if ttl is not None and ttl >= 0 and age > ttl:
        return True
    return False


def _normalize_components(components: Sequence[ComponentId]) -> tuple[ComponentId, ...]:
    if components is None:
        return ALL_COMPONENTS
    if isinstance(components, str):
        components = (components,)
    normalized: list[ComponentId] = []
    for item in components:
        if item not in ALL_COMPONENTS:
            raise ValueError(f"Unknown component: {item!r}")
        if item not in normalized:
            normalized.append(item)
    return tuple(normalized)


def _run_awaitable_sync(awaitable: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable)
    with contextlib.suppress(RuntimeError):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(awaitable)
        finally:
            loop.close()
    raise RuntimeError("Cannot synchronously await in a running event loop")


class PatcherService:
    """Check, approve, and apply updates for the MCP server and OpenCode CLI."""

    def __init__(
        self,
        checkers: Mapping[ComponentId, VersionChecker] | None = None,
        updaters: Mapping[ComponentId, ComponentUpdater] | None = None,
        *,
        repo_root: Path | None = None,
        repo: str = DEFAULT_MCP_GITHUB_REPO,
        supported_opencode_version: str | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.repo = repo
        self.repo_root = Path(repo_root) if repo_root is not None else None
        self._now_fn = now_fn
        if checkers is None:
            checkers = {
                "mcp": McpReleaseChecker(repo=repo),
                "opencode": OpenCodeReleaseChecker(
                    supported_version=supported_opencode_version,
                    repo_root=self.repo_root,
                ),
            }
        if updaters is None:
            updaters = {
                "mcp": McpUpdater(repo_root=repo_root, repo=repo),
                "opencode": OpenCodeUpdater(),
            }
        self._checkers = dict(checkers)
        self._updaters = dict(updaters)

    @property
    def checkers(self) -> Mapping[ComponentId, VersionChecker]:
        return dict(self._checkers)

    @property
    def updaters(self) -> Mapping[ComponentId, ComponentUpdater]:
        return dict(self._updaters)

    def check_for_updates(
        self,
        components: Sequence[ComponentId] = ALL_COMPONENTS,
    ) -> UpdatePlan:
        requested = _normalize_components(components)
        statuses: list[ComponentVersionStatus] = []
        for component in requested:
            checker = self._checkers.get(component)
            if checker is None:
                statuses.append(
                    ComponentVersionStatus(
                        component=component,
                        installed_version=None,
                        latest_version=None,
                        update_available=False,
                        source="unavailable",
                        error=f"No checker registered for component {component!r}",
                    )
                )
                continue
            try:
                status = checker.check()
            except Exception as exc:
                statuses.append(
                    ComponentVersionStatus(
                        component=component,
                        installed_version=None,
                        latest_version=None,
                        update_available=False,
                        source="error",
                        error=f"Version check failed: {exc}",
                    )
                )
                continue
            if not isinstance(status, ComponentVersionStatus):
                statuses.append(
                    ComponentVersionStatus(
                        component=component,
                        installed_version=None,
                        latest_version=None,
                        update_available=False,
                        source="error",
                        error="Checker returned an invalid status object",
                    )
                )
                continue
            statuses.append(status)
        now = self._now_fn() if self._now_fn is not None else datetime.now(timezone.utc)
        checked_at = now.isoformat() if isinstance(now, datetime) else str(now)
        mcp_checker = self._checkers.get("mcp")
        repo = (
            getattr(mcp_checker, "repo", None)
            if isinstance(getattr(mcp_checker, "repo", None), str)
            else self.repo
        )
        repo_root = self.repo_root
        if repo_root is None:
            candidate_root = getattr(mcp_checker, "repo_root", None)
            if candidate_root is not None:
                repo_root = Path(candidate_root)
        return UpdatePlan(
            checked_at=checked_at,
            components=tuple(statuses),
            mcp_repo=repo,
            repo_root=repo_root,
        )

    def apply_plan(
        self,
        plan: UpdatePlan,
        selected_components: Sequence[ComponentId],
        *,
        dry_run: bool = False,
        observer: PatchProgressObserver | None = None,
    ) -> tuple[ComponentPatchResult, ...]:
        selected = set(selected_components or ())
        results: list[ComponentPatchResult] = []
        for status in plan.components:
            component = status.component
            if not status.update_available:
                results.append(
                    ComponentPatchResult(
                        component=component,
                        previous_version=status.installed_version,
                        target_version=status.latest_version,
                        new_version=status.installed_version,
                        status="skipped",
                        steps=("no_update",),
                        restart_required=False,
                    )
                )
                continue
            if component not in selected:
                results.append(
                    ComponentPatchResult(
                        component=component,
                        previous_version=status.installed_version,
                        target_version=status.latest_version,
                        new_version=status.installed_version,
                        status="skipped",
                        steps=("not_selected",),
                        restart_required=False,
                    )
                )
                continue
            updater = self._updaters.get(component)
            if updater is None:
                results.append(
                    ComponentPatchResult(
                        component=component,
                        previous_version=status.installed_version,
                        target_version=status.latest_version,
                        new_version=status.installed_version,
                        status="failed",
                        steps=("no_updater",),
                        restart_required=False,
                        error=f"No updater registered for component {component!r}",
                    )
                )
                continue
            try:
                result = updater.apply(status, dry_run=dry_run, observer=observer)
            except Exception as exc:
                result = ComponentPatchResult(
                    component=component,
                    previous_version=status.installed_version,
                    target_version=status.latest_version,
                    new_version=status.installed_version,
                    status="failed",
                    steps=("exception",),
                    restart_required=False,
                    error=str(exc) or type(exc).__name__,
                )
            if not isinstance(result, ComponentPatchResult):
                result = ComponentPatchResult(
                    component=component,
                    previous_version=status.installed_version,
                    target_version=status.latest_version,
                    new_version=status.installed_version,
                    status="failed",
                    steps=("invalid_result",),
                    restart_required=False,
                    error="Updater returned an invalid result object",
                )
            results.append(result)
        return tuple(results)

    @staticmethod
    def _skipped_results(
        plan: UpdatePlan, reason: str
    ) -> tuple[ComponentPatchResult, ...]:
        return tuple(
            ComponentPatchResult(
                component=status.component,
                previous_version=status.installed_version,
                target_version=status.latest_version,
                new_version=status.installed_version,
                status="skipped",
                steps=(reason,),
                restart_required=False,
            )
            for status in plan.components
        )

    @staticmethod
    def _up_to_date_result(
        plan: UpdatePlan, decision: ApprovalDecision
    ) -> PatchRunResult:
        return PatchRunResult(
            plan=plan,
            decision=decision,
            results=PatcherService._skipped_results(plan, "up_to_date"),
            overall_status="up_to_date",
        )

    @staticmethod
    def _build_result(
        plan: UpdatePlan,
        decision: ApprovalDecision,
        results: tuple[ComponentPatchResult, ...],
        *,
        dry_run: bool,
    ) -> PatchRunResult:
        statuses = [item.status for item in results]
        failed = [s for s in statuses if s == "failed"]
        updated = [s for s in statuses if s == "updated"]
        dry = [s for s in statuses if s == "dry_run"]
        overall: PatchOverallStatus
        if dry_run:
            if failed:
                overall = "partial_failure" if (updated or dry) else "failed"
            elif dry:
                overall = "dry_run"
            else:
                overall = "up_to_date"
        else:
            if failed:
                overall = "partial_failure" if updated else "failed"
            elif updated:
                overall = "updated"
            else:
                overall = "up_to_date"
        return PatchRunResult(
            plan=plan,
            decision=decision,
            results=results,
            overall_status=overall,
        )

    def _prepare_decision(
        self, plan: UpdatePlan, decision: Any
    ) -> ApprovalDecision:
        if inspect.isawaitable(decision):
            decision = _run_awaitable_sync(decision)
        if not isinstance(decision, ApprovalDecision):
            return ApprovalDecision(
                approved=False,
                selected_components=(),
                reason="Interactor returned an invalid decision",
                source="error",
            )
        return decision

    def _effective_selection(
        self, plan: UpdatePlan, decision: ApprovalDecision
    ) -> tuple[ComponentId, ...]:
        if decision.selected_components:
            return tuple(
                component
                for component in decision.selected_components
                if component in plan.updatable_components
            )
        return plan.updatable_components

    def run(
        self,
        interactor: ApprovalInteractor,
        *,
        components: Sequence[ComponentId] = ALL_COMPONENTS,
        dry_run: bool = False,
        force_prompt: bool = False,
        observer: PatchProgressObserver | None = None,
    ) -> PatchRunResult:
        plan = self.check_for_updates(components)
        if not plan.has_updates and not force_prompt:
            return self._up_to_date_result(
                plan,
                ApprovalDecision(
                    approved=False,
                    selected_components=(),
                    reason="No updates available",
                    source="patcher",
                ),
            )
        try:
            decision = self._prepare_decision(plan, interactor.request_approval(plan))
        except Exception as exc:
            decision = ApprovalDecision(
                approved=False,
                selected_components=(),
                reason=f"Approval failed: {exc}",
                source="error",
            )
        if not decision.approved:
            if not plan.has_updates:
                return self._up_to_date_result(plan, decision)
            return PatchRunResult(
                plan=plan,
                decision=decision,
                results=self._skipped_results(plan, "declined"),
                overall_status="declined",
            )
        if not plan.has_updates:
            return self._up_to_date_result(plan, decision)
        results = self.apply_plan(
            plan,
            self._effective_selection(plan, decision),
            dry_run=dry_run,
            observer=observer,
        )
        return self._build_result(plan, decision, results, dry_run=dry_run)

    async def arun(
        self,
        interactor: ApprovalInteractor | AsyncApprovalInteractor,
        *,
        components: Sequence[ComponentId] = ALL_COMPONENTS,
        dry_run: bool = False,
        force_prompt: bool = False,
        observer: PatchProgressObserver | None = None,
    ) -> PatchRunResult:
        plan = self.check_for_updates(components)
        if not plan.has_updates and not force_prompt:
            return self._up_to_date_result(
                plan,
                ApprovalDecision(
                    approved=False,
                    selected_components=(),
                    reason="No updates available",
                    source="patcher",
                ),
            )
        try:
            outcome = interactor.request_approval(plan)
            if inspect.isawaitable(outcome):
                outcome = await outcome
            decision = self._prepare_decision(plan, outcome)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            decision = ApprovalDecision(
                approved=False,
                selected_components=(),
                reason=f"Approval failed: {exc}",
                source="error",
            )
        if not decision.approved:
            if not plan.has_updates:
                return self._up_to_date_result(plan, decision)
            return PatchRunResult(
                plan=plan,
                decision=decision,
                results=self._skipped_results(plan, "declined"),
                overall_status="declined",
            )
        if not plan.has_updates:
            return self._up_to_date_result(plan, decision)
        selection = self._effective_selection(plan, decision)
        results = await asyncio.to_thread(
            self.apply_plan,
            plan,
            selection,
            dry_run=dry_run,
            observer=observer,
        )
        return self._build_result(plan, decision, results, dry_run=dry_run)


def create_default_patcher(
    repo_root: Path | None = None,
    *,
    repo: str = DEFAULT_MCP_GITHUB_REPO,
    opencode_bin: str | None = None,
    npm_bin: str | None = None,
    drain_callback: Callable[[], Any] | None = None,
    runtime_dirs: Sequence[Path] | None = None,
    token: str | None = None,
    supported_opencode_version: str | None = None,
    timeout: float = 10.0,
) -> PatcherService:
    """Build a :class:`PatcherService` wired with production checkers/updaters."""

    mcp_checker = McpReleaseChecker(repo=repo, token=token, timeout=timeout)
    opencode_checker = OpenCodeReleaseChecker(
        opencode_bin=opencode_bin,
        supported_version=supported_opencode_version,
        repo_root=repo_root,
        timeout=timeout,
    )
    mcp_updater = McpUpdater(repo_root=repo_root, repo=repo)
    opencode_updater = OpenCodeUpdater(
        opencode_bin=opencode_bin,
        npm_bin=npm_bin,
        drain_callback=drain_callback,
        runtime_dirs=runtime_dirs,
    )
    return PatcherService(
        checkers={"mcp": mcp_checker, "opencode": opencode_checker},
        updaters={"mcp": mcp_updater, "opencode": opencode_updater},
        repo_root=repo_root,
        repo=repo,
        supported_opencode_version=supported_opencode_version,
    )


__all__ = [
    "CACHE_FILENAME",
    "PatcherService",
    "create_default_patcher",
    "default_update_cache_file",
    "is_cache_stale",
    "load_cached_update_plan",
    "save_cached_update_plan",
]
