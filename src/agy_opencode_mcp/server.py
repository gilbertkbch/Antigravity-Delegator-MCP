"""MCP server definition, tool registration, lifespan, and stdio entrypoint."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import mcp.server.stdio as _mcp_stdio
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from .config import ServerConfig
from .contract.models import (
    DelegationRulesResult,
    LimitsSpec,
    ListModelsResult,
    ModelSettingsResult,
    ModelSpec,
    ServerControlResult,
    TargetFiles,
    VerificationSpec,
    WorkerAbortResult,
    WorkerAwaitResult,
    WorkerStatusResult,
    WorktreeControlResult,
)
from .contract.validate import IsolationMode, ValidationError
from .daemon.http_client import OpenCodeClient, OpenCodeHTTPError
from .daemon.manager import DaemonPool, DaemonStartupError
from .delegation_rules import (
    delete_delegation_policy,
    read_delegation_rules,
    run_delegation_rules_form,
    write_delegation_policy,
)
from .harness.opencode import OpenCodeHarnessAdapter
from .logging_setup import configure_server_logging
from .patcher.interactions import (
    AutoApproveInteractor,
    McpElicitationInteractor,
    TkApprovalWindow,
)
from .patcher.interfaces import (
    ALL_COMPONENTS,
    ApprovalDecision,
    ComponentId,
    UpdatePlan,
)
from .patcher.service import (
    create_default_patcher,
    is_cache_stale,
    load_cached_update_plan,
    save_cached_update_plan,
)
from .state import (
    cleanup_dead_owner_daemons,
    legacy_runtime_dirs,
    read_delegator_enabled,
    state_file_signature,
)
from .stream.interactions import make_mcp_interaction_handler
from .stream.sanitize import sanitize_text
from .tools.delegation import DelegationService, ProgressCallback
from .tools.delegation.swarm import WorkerManager
from .util.git import GitError

logger = logging.getLogger(__name__)

DELEGATION_TOOL_NAMES: tuple[str, ...] = (
    "delegate_build",
    "delegate_discover",
    "opencode_list_models",
    "opencode_model_settings",
    "opencode_delegation_rules",
    "opencode_reply_interaction",
    "opencode_worktree_control",
    "delegate_spawn",
    "delegate_status",
    "delegate_await",
    "delegate_abort",
)
STATE_WATCH_INTERVAL_S = 0.1
DRAIN_TIMEOUT_S = 30.0
IDLE_EVICT_MAX_INTERVAL_S = 30.0
STARTUP_UPDATE_CHECK_TIMEOUT_S = 4.0
STARTUP_UPDATE_CHECK_HTTP_TIMEOUT_S = 2.0
_ORIGINAL_STDIO_SERVER = stdio_server

ToolSpec = tuple[Callable[..., Any], dict[str, Any]]

SERVER_INSTRUCTIONS = (
    "Delegate multi-line implementation, tests, refactors, and codebase exploration to a persistent "
    "OpenCode worker via `delegate_build` or `delegate_discover` rather than doing bulk work in the main context. "
    "Always specify a tight objective, the SMALLEST authorized `target_files` set (`modify`/`create`/`read_only`), "
    "behavioral `invariants`, and a real `verification.command`. Reuse `session_id` to continue hot sessions "
    "for related follow-ups (scope is re-authorized per turn and never sticky), but start a fresh session with a "
    "compact handoff digest when `telemetry.recommend_fresh_session` is true, when switching to an unrelated task "
    "or the next split slice, or when dispatching in parallel; the server never rotates `session_id` itself. "
    "Use `delegate_discover` for read-only exploration. Before drafting or dispatching a `delegate_build`, "
    "`delegate_discover`, or `delegate_spawn` work order, call `opencode_model_settings(action='get')` first "
    "and inspect `active_cooldowns`, `next_available_model`, and `all_models_on_cooldown`. In Option A, if "
    "`all_models_on_cooldown` is true, skip the delegation payload and handle the work inline in Antigravity "
    "until the earliest UTC `retry_at` window expires (or the user updates models); if "
    "`next_available_model` is non-null, proceed with `delegate_*` and omit `model` so the server "
    "automatically skips cooled-down models and preserves full #1 -> #2 -> #3 fallback cascading. "
    "By default, omit `model` so the server uses the user's configured default model (initial default: "
    "`opencode/deepseek-v4.1-flash-free`, customizable via `opencode_model_settings`); when `variant` is omitted "
    "or `default`, the server automatically prefers the model's `high` reasoning variant when it is advertised. "
    "When the active default model hits a rate limit, usage cap, or model/provider error, the server automatically "
    "tries the user's configured 0-3 ordered `fallback_models` (#1 -> #2 -> #3) without prompting and without "
    "changing the active `default_model`. If no fallbacks are configured or all configured models fail "
    "(`[Model fallback exhausted — hand over to Antigravity (AGY)]`), take over directly in Antigravity and do "
    "NOT delegate again until the reported estimated retry/expiry window passes (or the user updates models via "
    "`/opencode-models` or `agy-opencode config setup`). "
    "If a tool returns `status: \"needs_input\"` with a `pending_interaction`, ask the user via `ask_question` "
    "(or chat) and call `opencode_reply_interaction` to submit the reply and resume the paused turn. "
    "On `scope_violation`, `verification_failed`, `failed`, or `lease_conflict`, STOP automated retries and surface "
    "the JSON result and `artifact_path` to the user. On `partial` (soft-deadline wrap-up), continue the report's "
    "unchecked items in a fresh session instead of resending the same order. "
    "Use `isolation='auto'` (default) so parallel builds automatically run in isolated per-lane Git worktrees; "
    "manage lanes with `opencode_worktree_control` (`list`, `diff`, `merge`, `cleanup`). "
    "For parallel in-session swarm work, call `delegate_spawn` (build workers default to `isolation='worktree'`), "
    "track them with `delegate_status`, wait with `delegate_await` (default `mode='all'`; any worker entering "
    "`needs_input` satisfies the wait immediately), answer paused workers with `opencode_reply_interaction` "
    "(`wait=False` returns immediately, `wait=True` blocks until the resumed worker finishes or pauses again), "
    "and cancel with `delegate_abort`."
)


class _SessionRegistry:
    """Track the latest `ServerSession` seen per active client connection."""

    def __init__(self) -> None:
        self._sessions: dict[int, Any] = {}

    @staticmethod
    def _key(session: Any) -> int:
        connection = getattr(session, "_connection", None)
        outbound = getattr(connection, "outbound", None)
        if outbound is not None:
            return id(outbound)
        return id(session)

    def remember(self, session: Any | None) -> None:
        if session is None:
            return
        self._sessions[self._key(session)] = session

    async def notify_tools_changed(self, extra_session: Any | None = None) -> None:
        if extra_session is not None:
            self.remember(extra_session)
        for key, session in list(self._sessions.items()):
            sender = getattr(session, "send_tool_list_changed", None)
            if not callable(sender):
                continue
            try:
                await sender()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._sessions.pop(key, None)


class DelegationMCPServer(MCPServer):
    """MCPServer variant with dynamic delegation tool toggling and stdio listChanged capability."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.delegator_enabled: bool = True
        self.state_file: Path | None = None
        self._active_sessions = _SessionRegistry()
        self._state_watcher_task: asyncio.Task[None] | None = None
        self._idle_evict_task: asyncio.Task[None] | None = None
        self._update_check_task: asyncio.Task[None] | None = None

    def set_lifespan(self, lifespan: Callable[[MCPServer], Any]) -> None:
        """Install the lifespan after construction so wiring avoids forward references."""

        @asynccontextmanager
        async def wrapped(_server: Any) -> AsyncIterator[Any]:
            async with lifespan(self) as context:
                yield context

        self.settings.lifespan = lifespan
        self._lowlevel_server.lifespan = wrapped

    async def run_stdio_async(self) -> None:
        """Run the server over stdio advertising the tools list-changed capability."""
        stdio_cm = stdio_server
        if stdio_cm is _ORIGINAL_STDIO_SERVER:
            stdio_cm = getattr(_mcp_stdio, "stdio_server", stdio_cm)
        async with stdio_cm() as (read_stream, write_stream):
            await self._lowlevel_server.run(
                read_stream,
                write_stream,
                self._lowlevel_server.create_initialization_options(
                    notification_options=NotificationOptions(tools_changed=True)
                ),
            )


def _session_from_ctx(ctx: Any | None) -> Any | None:
    if ctx is None:
        return None
    try:
        return ctx.session
    except (AttributeError, ValueError):
        return None


def _progress_callback(ctx: Context | None) -> ProgressCallback | None:
    """Adapt an MCP `Context` to the delegation progress callback contract."""
    if ctx is None:
        return None

    async def report(step: float, msg: str) -> None:
        await ctx.report_progress(step, message=msg)

    return report


def _ctx_supports_elicitation(ctx: Any | None) -> bool:
    """Best-effort detection of whether an MCP context can present elicitation forms."""
    if ctx is None:
        return False
    if isinstance(ctx, Context):
        # A real MCP Context is only usable inside an active request, and the
        # client must advertise form elicitation support.
        try:
            session = ctx.request_context.session
        except Exception:
            return False
        capabilities = getattr(session, "client_capabilities", None)
        if capabilities is not None and getattr(capabilities, "elicitation", None) is None:
            return False
        return (
            callable(getattr(ctx, "elicit_form", None))
            or callable(getattr(ctx, "elicit", None))
            or callable(getattr(session, "elicit_form", None))
            or callable(getattr(session, "elicit", None))
        )
    owners: list[Any] = [ctx]
    try:
        session = getattr(ctx, "session", None)
    except Exception:
        session = None
    if session is not None:
        owners.append(session)
    try:
        request_context = getattr(ctx, "request_context", None)
        request_session = getattr(request_context, "session", None) if request_context is not None else None
    except Exception:
        request_session = None
    if request_session is not None:
        owners.append(request_session)
    for owner in owners:
        for attr in ("elicit_form", "elicit"):
            try:
                candidate = getattr(owner, attr, None)
            except Exception:
                candidate = None
            if callable(candidate):
                return True
    return False


def _make_confirmed_auto_interactor() -> Any:
    """Build an auto-approve interactor attributed to an explicit MCP confirmation."""
    try:
        return AutoApproveInteractor(source="mcp_confirmed")
    except TypeError:
        pass

    class _ConfirmedAutoApproveInteractor(AutoApproveInteractor):  # type: ignore[misc, valid-type]
        source = "mcp_confirmed"

        def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
            decision = super().request_approval(plan)
            return ApprovalDecision(
                approved=decision.approved,
                selected_components=decision.selected_components,
                reason=decision.reason or "confirmed via MCP",
                source="mcp_confirmed",
            )

    return _ConfirmedAutoApproveInteractor()


def _build_patcher(
    config: ServerConfig,
    *,
    drain_callback: Callable[[], Any] | None = None,
    timeout: float = 10.0,
) -> Any:
    runtime_dirs: list[Path] = []
    for candidate in (config.runtime_dir, *legacy_runtime_dirs()):
        path = Path(candidate)
        if path not in runtime_dirs:
            runtime_dirs.append(path)
    kwargs: dict[str, Any] = {
        "repo": config.mcp_github_repo,
        "opencode_bin": config.opencode_bin,
        "supported_opencode_version": config.supported_opencode_version,
        "timeout": timeout,
        "runtime_dirs": tuple(runtime_dirs),
    }
    if drain_callback is not None:
        kwargs["drain_callback"] = drain_callback
    return create_default_patcher(**kwargs)


async def _cached_updates_payload(cache_file: Path) -> dict[str, Any] | None:
    """Load the local cache without blocking the event loop; return data only if updates exist."""
    try:
        plan = await asyncio.to_thread(load_cached_update_plan, cache_file)
    except Exception:
        return None
    if plan is None:
        return None
    if isinstance(plan, dict):
        return plan if bool(plan.get("has_updates")) else None
    if not getattr(plan, "has_updates", False):
        return None
    try:
        return plan.to_dict()
    except Exception:
        return None


async def _startup_update_check(config: ServerConfig) -> None:
    """Run a short, non-blocking, window-free update check and persist its cache."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[None] = loop.create_future()
    cancelled = threading.Event()

    def _deliver(exc: Exception | None) -> None:
        if future.done():
            return
        if exc is not None:
            future.set_exception(exc)
        else:
            future.set_result(None)

    def _run() -> None:
        try:
            if cancelled.is_set():
                return
            patcher = _build_patcher(config, timeout=STARTUP_UPDATE_CHECK_HTTP_TIMEOUT_S)
            plan = patcher.check_for_updates()
            if cancelled.is_set():
                return
            save_cached_update_plan(plan, config.update_cache_file)
        except Exception as exc:
            if cancelled.is_set():
                return
            try:
                loop.call_soon_threadsafe(_deliver, exc)
            except RuntimeError:
                pass
        else:
            try:
                loop.call_soon_threadsafe(_deliver, None)
            except RuntimeError:
                pass

    # Use a daemon thread so a slow network probe never delays server/test shutdown.
    worker = threading.Thread(
        target=_run, name="agy-opencode-update-check", daemon=True
    )
    worker.start()
    try:
        await asyncio.wait_for(future, timeout=STARTUP_UPDATE_CHECK_TIMEOUT_S)
    except asyncio.CancelledError:
        cancelled.set()
        raise
    except Exception:
        cancelled.set()
        logger.warning("Startup update check failed", exc_info=True)


def _tool_result(payload: dict[str, Any], *, is_error: bool) -> CallToolResult:
    """Render a structured payload as a standard MCP tool result."""
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload))],
        structuredContent=payload,
        isError=is_error,
    )


@dataclass(slots=True)
class AppState:
    """Lifespan-managed server state."""

    config: ServerConfig
    daemon: DaemonPool
    client: OpenCodeClient
    service: DelegationService
    workers: WorkerManager


class _ToolToggleController:
    """Owns dynamic registration, state-file watching, and change notifications for delegation tools."""

    def __init__(
        self,
        mcp: DelegationMCPServer,
        daemon: DaemonPool,
        specs: dict[str, ToolSpec],
        control_spec: ToolSpec,
        sessions: _SessionRegistry,
        state_file: Path,
        service: DelegationService | None = None,
    ) -> None:
        self._mcp = mcp
        self._daemon = daemon
        self._specs = specs
        self._control_spec = control_spec
        self._sessions = sessions
        self._state_file = state_file
        self._service = service
        self._toggle_lock = asyncio.Lock()
        self._session_disabled = False
        self._toggle_generation = 0

    def register_initial_tools(self, *, enabled: bool) -> None:
        # Register in the historical order so existing tool listings stay stable.
        if enabled:
            for name in ("delegate_build", "delegate_discover", "opencode_list_models"):
                fn, kwargs = self._specs[name]
                self._mcp.add_tool(fn, **kwargs)
        control_fn, control_kwargs = self._control_spec
        self._mcp.add_tool(control_fn, **control_kwargs)
        if enabled:
            fn, kwargs = self._specs["opencode_reply_interaction"]
            self._mcp.add_tool(fn, **kwargs)
            fn, kwargs = self._specs["opencode_worktree_control"]
            self._mcp.add_tool(fn, **kwargs)
            for name in (
                "delegate_spawn",
                "delegate_status",
                "delegate_await",
                "delegate_abort",
                "opencode_model_settings",
                "opencode_delegation_rules",
            ):
                if name in self._specs:
                    fn, kwargs = self._specs[name]
                    self._mcp.add_tool(fn, **kwargs)

    async def sync_tools(self, enabled: bool) -> None:
        current = {tool.name for tool in await self._mcp.list_tools()}
        if enabled:
            for name in DELEGATION_TOOL_NAMES:
                if name not in current:
                    fn, kwargs = self._specs[name]
                    self._mcp.add_tool(fn, **kwargs)
        else:
            for name in DELEGATION_TOOL_NAMES:
                if name in current:
                    try:
                        self._mcp.remove_tool(name)
                    except ToolError:
                        pass
        self._mcp.delegator_enabled = enabled

    async def _apply_enabled_locked(
        self,
        enabled: bool,
        *,
        session: Any | None = None,
        force_notify: bool = False,
    ) -> int:
        """Sync tool visibility + notify and bump the toggle generation. Caller holds `_toggle_lock`."""
        changed = self._mcp.delegator_enabled != enabled
        await self.sync_tools(enabled)
        if force_notify or changed:
            await self._sessions.notify_tools_changed(session)
        self._toggle_generation += 1
        return self._toggle_generation

    async def _drain_and_stop(self, generation: int) -> bool:
        """Abort swarm workers, wait for in-flight turns, then stop the pool if still current.

        Everything runs outside `_toggle_lock` (with generation re-checks before and after) so
        `abort` and `status` requests stay responsive during the up-to-30s drain. Aborting workers
        is reversible: `abort_all()` does not set the manager's `_shutting_down` flag, so a later
        `enable` can spawn new workers again. If a newer enable/disable superseded this one,
        freshly used daemons are left alone.
        """
        async with self._toggle_lock:
            if generation != self._toggle_generation:
                return False
        workers = getattr(self._service, "swarm", None) if self._service is not None else None
        if workers is not None:
            try:
                await workers.abort_all(reason="delegator disabled")
            except Exception:
                logger.warning("Aborting swarm workers failed", exc_info=True)
        async with self._toggle_lock:
            if generation != self._toggle_generation:
                return False
        try:
            idle = await self._daemon.wait_until_idle(timeout_s=DRAIN_TIMEOUT_S)
            if not idle:
                logger.warning("Draining timed out after %.1fs; stopping pooled daemons.", DRAIN_TIMEOUT_S)
        except Exception:
            logger.warning("Draining active turns failed", exc_info=True)
        async with self._toggle_lock:
            if generation != self._toggle_generation:
                return False
            await self._daemon.stop_all()
        return True

    async def apply_enabled(
        self,
        enabled: bool,
        *,
        session: Any | None = None,
        force_notify: bool = False,
        stop_daemon: bool = False,
    ) -> None:
        async with self._toggle_lock:
            generation = await self._apply_enabled_locked(
                enabled,
                session=session,
                force_notify=force_notify,
            )
        if stop_daemon and not enabled:
            await self._drain_and_stop(generation)

    async def handle_control(
        self,
        service: DelegationService,
        action: Literal["status", "restart_daemon", "abort", "enable", "disable"],
        *,
        session_id: str | None = None,
        directory: str | None = None,
        scope: Literal["session", "global"] = "session",
        session: Any | None = None,
    ) -> ServerControlResult:
        if action in {"enable", "disable"}:
            enabled = action == "enable"
            async with self._toggle_lock:
                result = await service.server_control(
                    action,
                    session_id=session_id,
                    directory=directory,
                    scope=scope,
                )
                self._session_disabled = (not enabled) and scope == "session"
                generation = await self._apply_enabled_locked(
                    enabled,
                    session=session,
                    force_notify=True,
                )
            if action == "disable":
                await self._drain_and_stop(generation)
                # Rebuild status *after* the drain/stop so disable never reports a stale "ready" daemon.
                target_dir = Path(directory).expanduser().resolve() if directory else None
                daemon_status, daemon_statuses = service.daemon_statuses(target_dir)
                result = result.model_copy(
                    update={"daemon": daemon_status, "daemons": daemon_statuses}
                )
            return result

        if action == "status":
            session_disabled = self._session_disabled
            result = await service.server_control(
                action,
                session_id=session_id,
                directory=directory,
                scope=scope,
                session_disabled=session_disabled,
            )
            if session_disabled:
                if result.delegator_enabled != self._mcp.delegator_enabled:
                    result = result.model_copy(
                        update={"delegator_enabled": self._mcp.delegator_enabled}
                    )
            elif result.delegator_enabled != self._mcp.delegator_enabled:
                async with self._toggle_lock:
                    if (
                        not self._session_disabled
                        and result.delegator_enabled != self._mcp.delegator_enabled
                    ):
                        await self._apply_enabled_locked(result.delegator_enabled, session=session)
            config = getattr(service, "config", None)
            cache_file = getattr(config, "update_cache_file", None)
            if cache_file is not None:
                updates_payload = await _cached_updates_payload(cache_file)
                if updates_payload is not None:
                    result = result.model_copy(update={"updates_available": updates_payload})
            return result

        return await service.server_control(
            action,
            session_id=session_id,
            directory=directory,
            scope=scope,
        )

    async def watch_state_file(self, last_signature: tuple[int, int, int] | None) -> None:
        while True:
            await asyncio.sleep(STATE_WATCH_INTERVAL_S)
            signature = state_file_signature(self._state_file)
            if signature == last_signature:
                continue
            last_signature = signature
            enabled = read_delegator_enabled(self._state_file)
            generation: int | None = None
            async with self._toggle_lock:
                if enabled == self._mcp.delegator_enabled:
                    continue
                self._session_disabled = False
                generation = await self._apply_enabled_locked(enabled, force_notify=True)
            if not enabled and generation is not None:
                await self._drain_and_stop(generation)


def _server_control_spec(fn: Callable[..., Any]) -> ToolSpec:
    return (
        fn,
        {
            "name": "opencode_server_control",
            "title": "Control OpenCode Daemon",
            "description": (
                "Inspect daemon health/status ('status'), force a restart of the OpenCode daemon ('restart_daemon'), "
                "abort a turn ('abort'), turn delegation tools on/off ('enable'/'disable'), check for AGY MCP/OpenCode "
                "updates ('check_updates'), or apply updates ('patch'). For disable, `scope='session'` (default) affects "
                "only this MCP process, while `scope='global'` persists the toggle for all sibling MCP processes. "
                "For patch, prefer `ui='auto'`; when elicitation is unavailable it returns `{needs_approval: true, plan}` "
                "so you can ask the user before re-calling with `confirm=true`, or use `ui='window'` for a desktop prompt."
            ),
            "annotations": ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            ),
        },
    )


async def _periodic_idle_eviction(pool: DaemonPool, interval_s: float) -> None:
    """Evict idle pooled daemons once per interval while the lifespan is active."""
    while True:
        await asyncio.sleep(interval_s)
        try:
            await pool.evict_idle()
        except Exception:
            logger.warning("Periodic idle daemon eviction failed", exc_info=True)


def create_server(config: ServerConfig | None = None) -> MCPServer:
    """Create and configure the `Antigravity-Delegator-MCP` server."""
    cfg = config or ServerConfig.from_env()
    daemon = DaemonPool(cfg)
    server_log_path: Path | None = None
    try:
        server_log_path = configure_server_logging(
            cfg, secrets_provider=daemon.all_secret_values
        )
    except Exception:
        server_log_path = None
    client = OpenCodeClient(daemon)
    harness = OpenCodeHarnessAdapter(daemon, client, cfg)
    service = DelegationService(cfg, daemon, client, harness=harness)
    workers = service.swarm
    state_file = cfg.state_file
    initial_enabled = read_delegator_enabled(state_file)
    initial_state_signature = state_file_signature(state_file)
    app_state = AppState(
        config=cfg, daemon=daemon, client=client, service=service, workers=workers
    )

    sessions = _SessionRegistry()

    mcp = DelegationMCPServer(
        name="antigravity-delegation-mcp",
        title="Antigravity-Delegator-MCP",
        instructions=SERVER_INSTRUCTIONS,
    )
    mcp.delegator_enabled = initial_enabled
    mcp.state_file = state_file
    mcp._active_sessions = sessions

    def capture_session(ctx: Any | None) -> Any | None:
        session = _session_from_ctx(ctx)
        if session is not None:
            sessions.remember(session)
        return session

    async def _remember_session_middleware(ctx: Any, call_next: Any) -> Any:
        capture_session(getattr(ctx, "session", None))
        return await call_next(ctx)

    mcp._lowlevel_server.middleware.append(_remember_session_middleware)

    async def delegate_build(
        objective: str,
        target_files: TargetFiles,
        verification: VerificationSpec,
        session_id: str | None = None,
        invariants: list[str] | None = None,
        model: ModelSpec | None = None,
        limits: LimitsSpec | None = None,
        directory: str | None = None,
        isolation: IsolationMode = "auto",
        base_ref: str = "HEAD",
        worktree_id: str | None = None,
        ctx: Context | None = None,
    ) -> CallToolResult:
        capture_session(ctx)
        result, is_err = await service.delegate_build(
            objective=objective,
            target_files=target_files,
            verification=verification,
            session_id=session_id,
            invariants=invariants,
            model=model,
            limits=limits,
            directory=directory,
            isolation=isolation,
            base_ref=base_ref,
            worktree_id=worktree_id,
            on_progress=_progress_callback(ctx),
            on_interaction=make_mcp_interaction_handler(ctx),
        )
        return _tool_result(result.model_dump(), is_error=is_err)

    async def delegate_discover(
        objective: str,
        read_only: list[str] | None = None,
        session_id: str | None = None,
        model: ModelSpec | None = None,
        limits: LimitsSpec | None = None,
        directory: str | None = None,
        ctx: Context | None = None,
    ) -> CallToolResult:
        capture_session(ctx)
        result, is_err = await service.delegate_discover(
            objective=objective,
            read_only=read_only,
            session_id=session_id,
            model=model,
            limits=limits,
            directory=directory,
            on_progress=_progress_callback(ctx),
            on_interaction=make_mcp_interaction_handler(ctx),
        )
        return _tool_result(result.model_dump(), is_error=is_err)

    async def delegate_spawn(
        objective: str,
        mode: Literal["build", "discover"] = "build",
        target_files: TargetFiles | None = None,
        verification: VerificationSpec | None = None,
        invariants: list[str] | None = None,
        read_only: list[str] | None = None,
        session_id: str | None = None,
        parent_session_id: str | None = None,
        name: str | None = None,
        model: ModelSpec | None = None,
        limits: LimitsSpec | None = None,
        directory: str | None = None,
        isolation: IsolationMode | None = None,
        base_ref: str | None = None,
        worktree_id: str | None = None,
        ctx: Context | None = None,
    ) -> CallToolResult:
        capture_session(ctx)
        try:
            record = await workers.spawn(
                objective=objective,
                mode=mode,
                target_files=target_files,
                verification=verification,
                invariants=invariants,
                read_only=read_only,
                session_id=session_id,
                parent_session_id=parent_session_id,
                name=name,
                model=model,
                limits=limits,
                directory=directory,
                isolation=isolation,
                base_ref=base_ref,
                worktree_id=worktree_id,
            )
            return _tool_result(workers.info(record).model_dump(), is_error=False)
        except (ValidationError, DaemonStartupError, OpenCodeHTTPError, GitError) as exc:
            return _tool_result(
                {"error": sanitize_text(str(exc), daemon.all_secret_values())}, is_error=True
            )

    async def delegate_status(
        worker_ids: list[str] | None = None,
        mode: Literal["build", "discover"] | None = None,
        directory: str | None = None,
        ctx: Context | None = None,
    ) -> CallToolResult:
        capture_session(ctx)
        try:
            res: WorkerStatusResult = workers.status(
                worker_ids=worker_ids, mode=mode, directory=directory
            )
            return _tool_result(res.model_dump(), is_error=False)
        except (ValidationError, DaemonStartupError, OpenCodeHTTPError, GitError) as exc:
            return _tool_result(
                {"error": sanitize_text(str(exc), daemon.all_secret_values())}, is_error=True
            )

    async def delegate_await(
        worker_ids: list[str],
        mode: Literal["any", "all"] = "all",
        timeout_s: float = 600.0,
        ctx: Context | None = None,
    ) -> CallToolResult:
        capture_session(ctx)
        try:
            res: WorkerAwaitResult = await workers.await_workers(
                worker_ids,
                mode=mode,
                timeout_s=timeout_s,
                on_progress=_progress_callback(ctx),
            )
            return _tool_result(res.model_dump(), is_error=False)
        except (ValidationError, DaemonStartupError, OpenCodeHTTPError, GitError) as exc:
            return _tool_result(
                {"error": sanitize_text(str(exc), daemon.all_secret_values())}, is_error=True
            )

    async def delegate_abort(
        worker_id: str,
        directory: str | None = None,
        ctx: Context | None = None,
    ) -> CallToolResult:
        capture_session(ctx)
        try:
            res: WorkerAbortResult = await workers.abort(worker_id, directory=directory)
            return _tool_result(res.model_dump(), is_error=False)
        except (ValidationError, DaemonStartupError, OpenCodeHTTPError, GitError) as exc:
            return _tool_result(
                {"error": sanitize_text(str(exc), daemon.all_secret_values())}, is_error=True
            )

    async def opencode_list_models(
        provider: str | None = None,
        directory: str | None = None,
        ctx: Context | None = None,
    ) -> CallToolResult:
        capture_session(ctx)
        try:
            res: ListModelsResult = await service.list_models(provider=provider, directory=directory)
            return _tool_result(res.model_dump(), is_error=False)
        except (DaemonStartupError, OpenCodeHTTPError) as exc:
            return _tool_result({"error": str(exc)}, is_error=True)

    def _make_drain_callback() -> Callable[[], Any]:
        main_loop = asyncio.get_running_loop()

        async def _drain() -> None:
            try:
                await daemon.wait_until_idle(timeout_s=DRAIN_TIMEOUT_S)
            except Exception:
                logger.warning("Draining pooled daemons before update failed", exc_info=True)
            try:
                await daemon.stop_all()
            except Exception:
                logger.warning("Stopping pooled daemons before update failed", exc_info=True)

        def _drain_callback() -> Any:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                try:
                    future = asyncio.run_coroutine_threadsafe(_drain(), main_loop)
                    future.result(timeout=DRAIN_TIMEOUT_S + 5.0)
                except Exception:
                    logger.warning("Update daemon drain callback failed", exc_info=True)
                return None
            return _drain()

        return _drain_callback

    async def _check_updates_plan(selected: tuple[ComponentId, ...]) -> UpdatePlan:
        def _run() -> UpdatePlan:
            patcher = _build_patcher(cfg)
            plan = patcher.check_for_updates(selected)
            try:
                save_cached_update_plan(plan, cfg.update_cache_file)
            except Exception:
                logger.warning("Saving update cache failed", exc_info=True)
            return plan

        return await asyncio.to_thread(_run)

    async def _handle_update_control(
        action: Literal["check_updates", "patch"],
        *,
        ui: Literal["auto", "window", "elicitation"],
        components: list[Literal["mcp", "opencode"]] | None,
        dry_run: bool,
        confirm: bool,
        ctx: Context | None,
    ) -> CallToolResult:
        selected: tuple[ComponentId, ...] = (
            tuple(components) if components is not None else ALL_COMPONENTS
        )
        try:
            if action == "check_updates":
                plan = await _check_updates_plan(selected)
                return _tool_result(plan.to_dict(), is_error=False)
            if confirm:
                interactor: Any = _make_confirmed_auto_interactor()
            elif ui == "window":
                interactor = TkApprovalWindow()
            elif ui == "elicitation":
                interactor = McpElicitationInteractor(ctx)
            elif _ctx_supports_elicitation(ctx):
                interactor = McpElicitationInteractor(ctx)
            else:
                plan = await _check_updates_plan(selected)
                return _tool_result(
                    {"needs_approval": True, "plan": plan.to_dict()},
                    is_error=False,
                )
            drain_callback = _make_drain_callback()
            patcher = _build_patcher(cfg, drain_callback=drain_callback)
            result = await patcher.arun(
                interactor,
                components=selected,
                dry_run=dry_run,
            )
            try:
                save_cached_update_plan(result.plan, cfg.update_cache_file)
            except Exception:
                logger.warning("Saving update cache failed", exc_info=True)
            payload = result.to_dict()
            is_error = result.overall_status in {"failed", "partial_failure"}
            return _tool_result(payload, is_error=is_error)
        except Exception as exc:
            logger.warning("Patcher control action failed", exc_info=True)
            return _tool_result({"error": str(exc)}, is_error=True)

    async def opencode_server_control(
        action: Literal[
            "status",
            "restart_daemon",
            "abort",
            "enable",
            "disable",
            "check_updates",
            "patch",
        ] = "status",
        session_id: str | None = None,
        directory: str | None = None,
        scope: Literal["session", "global"] = "session",
        ui: Literal["auto", "window", "elicitation"] = "auto",
        components: list[Literal["mcp", "opencode"]] | None = None,
        dry_run: bool = False,
        confirm: bool = False,
        ctx: Context | None = None,
    ) -> CallToolResult:
        try:
            session = capture_session(ctx)
            if action in {"check_updates", "patch"}:
                return await _handle_update_control(
                    action,
                    ui=ui,
                    components=components,
                    dry_run=dry_run,
                    confirm=confirm,
                    ctx=ctx,
                )
            res: ServerControlResult = await controller.handle_control(
                service,
                action,
                session_id=session_id,
                directory=directory,
                scope=scope,
                session=session,
            )
            return _tool_result(res.model_dump(), is_error=False)
        except (ValidationError, DaemonStartupError, OpenCodeHTTPError) as exc:
            return _tool_result({"error": str(exc)}, is_error=True)

    async def opencode_reply_interaction(
        session_id: str,
        interaction_kind: Literal["permission", "form"],
        request_id: str,
        decision: Literal["once", "always", "reject"] | None = None,
        answer: dict[str, Any] | None = None,
        message: str | None = None,
        cancel: bool = False,
        directory: str | None = None,
        wait: bool = False,
        ctx: Context | None = None,
    ) -> CallToolResult:
        capture_session(ctx)
        payload, is_err = await service.reply_interaction(
            session_id=session_id,
            interaction_kind=interaction_kind,
            request_id=request_id,
            decision=decision,
            answer=answer,
            message=message,
            cancel=cancel,
            directory=directory,
            wait=wait,
            on_progress=_progress_callback(ctx),
            on_interaction=make_mcp_interaction_handler(ctx),
        )
        return _tool_result(payload, is_error=is_err)

    async def opencode_worktree_control(
        action: Literal["list", "diff", "merge", "cleanup"] = "list",
        lane_id: str | None = None,
        strategy: Literal["merge", "squash", "cherry-pick"] = "merge",
        force: bool = False,
        directory: str | None = None,
        ctx: Context | None = None,
    ) -> CallToolResult:
        capture_session(ctx)
        try:
            res: WorktreeControlResult = await service.worktree_control(
                action,
                lane_id=lane_id,
                strategy=strategy,
                force=force,
                directory=directory,
            )
            return _tool_result(res.model_dump(), is_error=False)
        except (ValidationError, GitError, DaemonStartupError, OpenCodeHTTPError) as exc:
            return _tool_result({"error": str(exc)}, is_error=True)

    async def opencode_model_settings(
        action: Literal["get", "set", "reset"] = "get",
        default_model: dict[str, str] | str | None = None,
        fallback_models: list[dict[str, str] | str] | None = None,
        ctx: Context | None = None,
    ) -> CallToolResult:
        capture_session(ctx)
        try:
            res: ModelSettingsResult = service.manage_model_settings(
                action,
                default_model=default_model,
                fallback_models=fallback_models,
            )
            return _tool_result(res.model_dump(), is_error=False)
        except ValidationError as exc:
            return _tool_result({"error": str(exc)}, is_error=True)

    async def opencode_delegation_rules(
        action: Literal["get", "form", "set", "reset"] = "get",
        what_to_delegate: str | None = None,
        what_not_to_delegate: str | None = None,
        ui: Literal["auto", "elicitation", "window", "none"] = "auto",
        ctx: Context | None = None,
    ) -> CallToolResult:
        capture_session(ctx)
        try:
            if action == "get":
                snapshot = read_delegation_rules()
                msg = (
                    f"Loaded global delegation policy from {snapshot.policy_file}."
                    if snapshot.policy_exists
                    else f"No global delegation policy file at {snapshot.policy_file}; plugin defaults apply."
                )
                payload = snapshot.to_payload(action="get", message=msg)
                return _tool_result(DelegationRulesResult(**payload).model_dump(), is_error=False)

            if action == "set":
                snapshot = write_delegation_policy(
                    what_to_delegate=what_to_delegate or "",
                    what_not_to_delegate=what_not_to_delegate or "",
                )
                payload = snapshot.to_payload(
                    action="set",
                    message=f"Updated global delegation policy: {snapshot.policy_file}",
                )
                return _tool_result(DelegationRulesResult(**payload).model_dump(), is_error=False)

            if action == "reset":
                removed, snapshot = delete_delegation_policy()
                msg = (
                    f"Removed global delegation policy: {snapshot.policy_file}"
                    if removed
                    else f"Global delegation policy is already absent: {snapshot.policy_file}"
                )
                payload = snapshot.to_payload(action="reset", message=msg)
                return _tool_result(DelegationRulesResult(**payload).model_dump(), is_error=False)

            if action == "form":
                form_status, form_source, delegate_val, not_delegate_val = (
                    await run_delegation_rules_form(ctx=ctx, ui=ui)
                )
                if form_status == "submitted":
                    snapshot = write_delegation_policy(
                        what_to_delegate=delegate_val,
                        what_not_to_delegate=not_delegate_val,
                    )
                    payload = snapshot.to_payload(
                        action="form",
                        form_status=form_status,
                        form_source=form_source,
                        message=f"Updated global delegation policy: {snapshot.policy_file}",
                    )
                elif form_status in ("cancelled", "declined"):
                    snapshot = read_delegation_rules()
                    payload = snapshot.to_payload(
                        action="form",
                        form_status=form_status,
                        form_source=form_source,
                        message=f"Delegation rules form {form_status}; no changes were made.",
                    )
                else:
                    snapshot = read_delegation_rules()
                    payload = snapshot.to_payload(
                        action="form",
                        form_status="unavailable",
                        form_source=None,
                        message=(
                            "Interactive form is unavailable in this environment. "
                            "Ask the user directly in chat for 'What to delegate' and "
                            "'What not to delegate' (both optional, leave empty if none, "
                            "with no suggestions), then call opencode_delegation_rules(action='set', ...)."
                        ),
                    )
                return _tool_result(DelegationRulesResult(**payload).model_dump(), is_error=False)

            return _tool_result({"error": f"Unsupported action: {action!r}"}, is_error=True)
        except OSError as exc:
            return _tool_result({"error": str(exc)}, is_error=True)

    specs = _delegation_tool_specs_from_callables(
        delegate_build=delegate_build,
        delegate_discover=delegate_discover,
        opencode_list_models=opencode_list_models,
        opencode_model_settings=opencode_model_settings,
        opencode_delegation_rules=opencode_delegation_rules,
        opencode_reply_interaction=opencode_reply_interaction,
        opencode_worktree_control=opencode_worktree_control,
        delegate_spawn=delegate_spawn,
        delegate_status=delegate_status,
        delegate_await=delegate_await,
        delegate_abort=delegate_abort,
    )
    controller = _ToolToggleController(
        mcp,
        daemon,
        specs,
        _server_control_spec(opencode_server_control),
        sessions,
        state_file,
        service=service,
    )
    controller.register_initial_tools(enabled=initial_enabled)

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[AppState]:
        logger.info(
            "Antigravity-Delegator-MCP server starting (log=%s)",
            server_log_path if server_log_path is not None else "disabled",
        )
        try:
            await asyncio.to_thread(cleanup_dead_owner_daemons, cfg.runtime_dir)
        except Exception:
            logger.warning("Owner manifest sweep failed", exc_info=True)
        watcher_task = asyncio.create_task(controller.watch_state_file(initial_state_signature))
        mcp._state_watcher_task = watcher_task
        evict_task: asyncio.Task[None] | None = None
        if cfg.daemon_idle_ttl_s > 0:
            evict_interval = min(
                IDLE_EVICT_MAX_INTERVAL_S, max(0.05, cfg.daemon_idle_ttl_s / 2)
            )
            evict_task = asyncio.create_task(_periodic_idle_eviction(daemon, evict_interval))
        mcp._idle_evict_task = evict_task
        update_check_task: asyncio.Task[None] | None = None
        if cfg.auto_check_updates:
            try:
                cache_stale = is_cache_stale(
                    cfg.update_cache_file, max_age_s=cfg.update_check_interval_s
                )
            except Exception:
                cache_stale = False
            if cache_stale:
                update_check_task = asyncio.create_task(
                    _startup_update_check(cfg), name="agy-opencode-update-check"
                )
        mcp._update_check_task = update_check_task
        try:
            yield app_state
        finally:
            background_tasks = [
                task
                for task in (watcher_task, evict_task, update_check_task)
                if task is not None
            ]
            for task in background_tasks:
                task.cancel()
            for task in background_tasks:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.warning("background task stopped with error", exc_info=True)
            if mcp._state_watcher_task is watcher_task:
                mcp._state_watcher_task = None
            if mcp._idle_evict_task is evict_task:
                mcp._idle_evict_task = None
            if mcp._update_check_task is update_check_task:
                mcp._update_check_task = None
            try:
                await workers.shutdown(reason="server shutdown")
            except Exception:
                logger.warning("Swarm worker shutdown failed", exc_info=True)
            try:
                await service.release_paused_turns()
            except Exception:
                logger.warning("Paused-turn lease cleanup failed", exc_info=True)
            await client.close()
            await daemon.stop_all()
            await daemon.remove_manifest()
            logger.info("Antigravity-Delegator-MCP server shutting down")

    mcp.set_lifespan(lifespan)
    return mcp


def _delegation_tool_specs_from_callables(
    *,
    delegate_build: Callable[..., Any],
    delegate_discover: Callable[..., Any],
    opencode_list_models: Callable[..., Any],
    opencode_reply_interaction: Callable[..., Any],
    opencode_worktree_control: Callable[..., Any] | None = None,
    opencode_model_settings: Callable[..., Any] | None = None,
    opencode_delegation_rules: Callable[..., Any] | None = None,
    delegate_spawn: Callable[..., Any] | None = None,
    delegate_status: Callable[..., Any] | None = None,
    delegate_await: Callable[..., Any] | None = None,
    delegate_abort: Callable[..., Any] | None = None,
) -> dict[str, ToolSpec]:
    """Build the exact metadata for the toggleable delegation tools."""
    specs: dict[str, ToolSpec] = {
        "delegate_build": (
            delegate_build,
            {
                "name": "delegate_build",
                "title": "Delegate Scoped Build/Fix/Refactor Work Order",
                "description": (
                    "Execute a scoped work order in a persistent OpenCode session with pre/post git Scope Guard, "
                    "live streaming Token Guard, independent verification, and automatic markdown archival. "
                    "Pass `session_id` to continue an existing OpenCode session (scope is re-authorized every turn). "
                    "`isolation='auto'` (default) uses the shared tree for a lone build and transparently upgrades "
                    "to an isolated per-lane Git worktree when another build is active; `isolation='shared'` fails "
                    "fast with `status='lease_conflict'` on overlapping file leases."
                ),
                "annotations": ToolAnnotations(
                    read_only_hint=False,
                    destructive_hint=True,
                    idempotent_hint=False,
                    open_world_hint=True,
                ),
            },
        ),
        "delegate_discover": (
            delegate_discover,
            {
                "name": "delegate_discover",
                "title": "Delegate Read-Only Codebase Discovery",
                "description": (
                    "Offload read-only codebase exploration into an isolated OpenCode session without polluting "
                    "the main context. Post-execution Scope Guard asserts zero working-tree changes."
                ),
                "annotations": ToolAnnotations(
                    read_only_hint=True,
                    destructive_hint=False,
                    idempotent_hint=False,
                    open_world_hint=True,
                ),
            },
        ),
        "opencode_list_models": (
            opencode_list_models,
            {
                "name": "opencode_list_models",
                "title": "List OpenCode Models",
                "description": "Enumerate available OpenCode models and providers from the running daemon.",
                "annotations": ToolAnnotations(
                    read_only_hint=True,
                    destructive_hint=False,
                    idempotent_hint=True,
                    open_world_hint=False,
                ),
            },
        ),
        "opencode_reply_interaction": (
            opencode_reply_interaction,
            {
                "name": "opencode_reply_interaction",
                "title": "Reply to OpenCode Interaction and Resume Turn",
                "description": (
                    "Submit a user's reply (or cancellation) to a pending OpenCode permission or form interaction "
                    "surfaced via `status: 'needs_input'`, then resume streaming, Scope Guard, verification, and archival. "
                    "Works for both synchronous turns and background swarm workers; set `wait=True` to block until "
                    "the resumed worker finishes or pauses again."
                ),
                "annotations": ToolAnnotations(
                    read_only_hint=False,
                    destructive_hint=True,
                    idempotent_hint=False,
                    open_world_hint=True,
                ),
            },
        ),
    }
    if opencode_worktree_control is not None:
        specs["opencode_worktree_control"] = (
            opencode_worktree_control,
            {
                "name": "opencode_worktree_control",
                "title": "Manage OpenCode Worktree Lanes",
                "description": (
                    "Inspect and integrate per-lane Git worktrees created for isolated parallel builds: "
                    "'list' managed lanes, 'diff' a lane against the main HEAD, 'merge' a lane "
                    "(`strategy='merge'|'squash'|'cherry-pick'`; dirty lane edits are auto-committed first), "
                    "or 'cleanup' a lane and its `agy-oc/<lane_id>` branch (`force=True` for dirty or unmerged lanes)."
                ),
                "annotations": ToolAnnotations(
                    read_only_hint=False,
                    destructive_hint=True,
                    idempotent_hint=False,
                    open_world_hint=False,
                ),
            },
        )
    if delegate_spawn is not None:
        specs["delegate_spawn"] = (
            delegate_spawn,
            {
                "name": "delegate_spawn",
                "title": "Spawn Background OpenCode Worker",
                "description": (
                    "Launch a non-blocking background OpenCode worker (`mode='build'` or `'discover'`) and return "
                    "its `worker_id` immediately. Build workers default to `isolation='worktree'` (pass "
                    "`isolation='auto'` or `'shared'` to opt out); `isolation`, `base_ref`, and `worktree_id` are "
                    "rejected for discover. Optional `parent_session_id` links the new session via OpenCode "
                    "`parentID` only when the parent shares the worker's working tree; `name` labels the worker. "
                    "Track it with `delegate_status`, wait with `delegate_await`, and stop it with `delegate_abort`."
                ),
                "annotations": ToolAnnotations(
                    read_only_hint=False,
                    destructive_hint=True,
                    idempotent_hint=False,
                    open_world_hint=True,
                ),
            },
        )
    if delegate_status is not None:
        specs["delegate_status"] = (
            delegate_status,
            {
                "name": "delegate_status",
                "title": "Inspect Swarm Worker Status",
                "description": (
                    "Return a non-blocking snapshot of background workers (`state`, `session_id`, `directory`, "
                    "`isolation`, `latest_breadcrumb`, `elapsed_s`, `pending_interaction`, `result`), optionally "
                    "filtered by `worker_ids`, `mode`, or `directory`."
                ),
                "annotations": ToolAnnotations(
                    read_only_hint=True,
                    destructive_hint=False,
                    idempotent_hint=True,
                    open_world_hint=False,
                ),
            },
        )
    if delegate_await is not None:
        specs["delegate_await"] = (
            delegate_await,
            {
                "name": "delegate_await",
                "title": "Await Swarm Workers",
                "description": (
                    "Block until the listed background workers satisfy `mode='any'` or `mode='all'` (default), or "
                    "`timeout_s` (default 600s) elapses, emitting ~30s progress heartbeats. Any worker entering "
                    "`needs_input` satisfies the wait immediately in both modes so you can answer via "
                    "`opencode_reply_interaction`."
                ),
                "annotations": ToolAnnotations(
                    read_only_hint=True,
                    destructive_hint=False,
                    idempotent_hint=True,
                    open_world_hint=False,
                ),
            },
        )
    if opencode_model_settings is not None:
        specs["opencode_model_settings"] = (
            opencode_model_settings,
            {
                "name": "opencode_model_settings",
                "title": "Customize Default & Top-3 Fallback Models",
                "description": (
                    "Read (`action='get'`), update (`action='set'`), or reset (`action='reset'`) the "
                    "persisted default delegation model and 0-3 optional ordered automatic fallback alternatives. "
                    "Hot-reloads immediately with no restart required."
                ),
                "annotations": ToolAnnotations(
                    read_only_hint=False,
                    destructive_hint=False,
                    idempotent_hint=True,
                    open_world_hint=False,
                ),
            },
        )
    if opencode_delegation_rules is not None:
        specs["opencode_delegation_rules"] = (
            opencode_delegation_rules,
            {
                "name": "opencode_delegation_rules",
                "title": "Inspect & Configure Global Delegation Rules",
                "description": (
                    "Read (`action='get'`), launch an interactive no-suggestion form (`action='form'`), "
                    "update (`action='set'`), or remove (`action='reset'`) the global delegation policy rule "
                    "at `~/.gemini/config/rules/antigravity-delegation-policy.md` (with MCP + version metadata)."
                ),
                "annotations": ToolAnnotations(
                    read_only_hint=False,
                    destructive_hint=False,
                    idempotent_hint=True,
                    open_world_hint=False,
                ),
            },
        )
    if delegate_abort is not None:
        specs["delegate_abort"] = (
            delegate_abort,
            {
                "name": "delegate_abort",
                "title": "Abort Background OpenCode Worker",
                "description": (
                    "Cancel a background worker by `worker_id`, abort its OpenCode session, and release its file "
                    "lease and daemon references. Safe to call on an already-finished worker (`aborted=false`)."
                ),
                "annotations": ToolAnnotations(
                    read_only_hint=False,
                    destructive_hint=True,
                    idempotent_hint=True,
                    open_world_hint=True,
                ),
            },
        )
    return specs


def main(argv: Sequence[str] | None = None) -> None:
    """Run the MCP server over stdio, or dispatch CLI control subcommands."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in {
        "status",
        "enable",
        "disable",
        "update",
        "config",
        "doctor",
        "logs",
        "setup",
        "uninstall",
    }:
        from . import cli

        rc = cli.main(args)
        if rc:
            raise SystemExit(rc)
        return
    if args and args[0] == "serve":
        args = args[1:]
    if args:
        print(
            "[agy-opencode-mcp] usage: agy-opencode-mcp [serve|status|enable|disable|update|config|doctor|logs|setup|uninstall]",
            file=sys.stderr,
        )
        raise SystemExit(2)
    try:
        server = create_server()
        server.run("stdio")
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"[agy-opencode-mcp] fatal error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
