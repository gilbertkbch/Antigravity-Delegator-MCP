"""Command-line control for the OpenCode delegation toggle and daemon."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .config import ServerConfig
from .patcher.interactions import (
    AutoApproveInteractor,
    CliApprovalInteractor,
    TkApprovalWindow,
)
from .patcher.interfaces import ALL_COMPONENTS, ComponentId
from .patcher.service import create_default_patcher, save_cached_update_plan
from .state import (
    cleanup_dead_owner_daemons,
    cleanup_orphan_pid,
    is_opencode_pid_alive,
    legacy_runtime_dirs,
    list_owner_manifests,
    read_delegator_enabled,
    read_pid_file,
    write_delegator_enabled,
)

PLUGIN_NAME = "antigravity-delegation-mcp"
ENABLE_MESSAGE = "Opencode delegate has been successfully turned on."
DISABLE_MESSAGE = "Opencode delegate has been successfully turned off."


def _run_agy_plugin(action: str, *, plugin_name: str = PLUGIN_NAME) -> dict[str, Any]:
    """Best-effort `agy plugin <action> antigravity-delegation-mcp`, graceful when agy is missing."""
    command = ["agy", "plugin", action, plugin_name]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "command": command,
            "executed": False,
            "ok": False,
            "returncode": None,
            "detail": str(exc),
        }
    detail = (completed.stderr or completed.stdout or "").strip()
    return {
        "command": command,
        "executed": True,
        "ok": completed.returncode == 0,
        "returncode": completed.returncode,
        "detail": detail,
    }


def status(config: ServerConfig | None = None) -> dict[str, Any]:
    """Return the persisted delegator toggle state, legacy PID metadata, and owner manifests."""
    cfg = config or ServerConfig.from_env()
    state_file = cfg.state_file
    pid_file = cfg.pid_file
    pid = read_pid_file(pid_file)
    manifests = [
        {
            "path": str(path),
            "mcp_pid": manifest.mcp_pid,
            "started_at": manifest.started_at,
            "daemons": [entry.to_dict() for entry in manifest.daemons],
        }
        for path, manifest in list_owner_manifests(cfg.runtime_dir)
    ]
    return {
        "enabled": read_delegator_enabled(state_file),
        "state_file": str(state_file),
        "pid_file": str(pid_file),
        "pid": pid,
        "pid_alive": bool(pid is not None and is_opencode_pid_alive(pid)),
        "runtime_dir": str(cfg.runtime_dir),
        "manifests": manifests,
    }


def set_enabled(enabled: bool, config: ServerConfig | None = None) -> dict[str, Any]:
    """Persist the enabled flag, sync the companion plugin, and clean up daemon PIDs on disable."""
    cfg = config or ServerConfig.from_env()
    state_file = cfg.state_file
    reaped: list[int] = []
    if enabled:
        write_delegator_enabled(state_file, True)
        plugin = _run_agy_plugin("enable")
        message = ENABLE_MESSAGE
    else:
        write_delegator_enabled(state_file, False)
        reaped = cleanup_dead_owner_daemons(cfg.runtime_dir)
        # Also reap dead owner daemons left in previous-version runtime directories.
        for legacy_dir in legacy_runtime_dirs():
            if legacy_dir.is_dir():
                reaped.extend(cleanup_dead_owner_daemons(legacy_dir))
        cleanup_orphan_pid(cfg.pid_file)
        plugin = _run_agy_plugin("disable")
        message = DISABLE_MESSAGE
    payload: dict[str, Any] = {
        "enabled": enabled,
        "state_file": str(state_file),
        "message": message,
        "plugin": plugin,
    }
    if not enabled:
        payload["reaped_pids"] = reaped
    return payload


def enable(config: ServerConfig | None = None) -> dict[str, Any]:
    """Enable delegation and persist the global state file."""
    return set_enabled(True, config)


def disable(config: ServerConfig | None = None) -> dict[str, Any]:
    """Disable delegation, stop any recorded daemon PID, and persist the state file."""
    return set_enabled(False, config)


def _build_patcher(config: ServerConfig) -> Any:
    runtime_dirs: list[Path] = []
    for candidate in (config.runtime_dir, *legacy_runtime_dirs()):
        path = Path(candidate)
        if path not in runtime_dirs:
            runtime_dirs.append(path)
    return create_default_patcher(
        repo=config.mcp_github_repo,
        opencode_bin=config.opencode_bin,
        supported_opencode_version=config.supported_opencode_version,
        runtime_dirs=tuple(runtime_dirs),
    )


def _build_cli_probe(config: ServerConfig) -> Any:
    from .daemon.manager import resolve_opencode_binary
    from .harness.cli_probe import OpenCodeCliProbe

    return OpenCodeCliProbe(lambda: resolve_opencode_binary(config.opencode_bin))


def _make_cli_interactor(*, json_output: bool) -> CliApprovalInteractor:
    if json_output:
        # Keep stdout machine-readable when --json is combined with an interactive CLI prompt.
        try:
            return CliApprovalInteractor(output_stream=sys.stderr)
        except TypeError:  # pragma: no cover - defensive for test doubles
            return CliApprovalInteractor()
    return CliApprovalInteractor()


def _select_update_interactor(args: argparse.Namespace) -> Any:
    if bool(getattr(args, "assume_yes", False)):
        return AutoApproveInteractor()
    if getattr(args, "ui", "window") == "cli":
        return _make_cli_interactor(json_output=bool(getattr(args, "json_output", False)))
    return TkApprovalWindow()


def _selected_components(args: argparse.Namespace) -> tuple[ComponentId, ...]:
    raw = getattr(args, "component", None) or []
    if not raw:
        return ALL_COMPONENTS
    return tuple(raw)


def _save_update_cache(plan: Any, config: ServerConfig) -> None:
    try:
        save_cached_update_plan(plan, config.update_cache_file)
    except Exception:
        # Cache writes are best-effort and must never break the update command.
        pass


def _run_update(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    config = ServerConfig.from_env()
    components = _selected_components(args)
    check_only = bool(getattr(args, "check_only", False))
    dry_run = bool(getattr(args, "dry_run", False))
    mode = "check" if check_only else ("dry_run" if dry_run else "run")
    try:
        patcher = _build_patcher(config)
        if check_only:
            plan = patcher.check_for_updates(components)
            _save_update_cache(plan, config)
            payload: dict[str, Any] = plan.to_dict()
            payload["command"] = "update"
            payload["mode"] = "check"
            return payload, 0

        interactor = _select_update_interactor(args)
        result = patcher.run(
            interactor,
            components=components,
            dry_run=dry_run,
            force_prompt=bool(getattr(args, "force_prompt", False)),
        )
    except Exception as exc:
        payload = {
            "command": "update",
            "mode": mode,
            "overall_status": "failed",
            "error": str(exc),
            "results": [],
        }
        return payload, 1

    _save_update_cache(result.plan, config)
    payload = result.to_dict()
    payload["command"] = "update"
    payload["mode"] = mode
    rc = 1 if result.overall_status in {"failed", "partial_failure"} else 0
    return payload, rc


def _run_config(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from .settings import (
        load_settings,
        reset_model_settings,
        update_model_settings,
    )

    cfg = ServerConfig.from_env()
    action = getattr(args, "config_action", None) or "show"
    if action == "show":
        current = load_settings(cfg.settings_file)
        return (
            {
                "command": "config",
                "action": "show",
                "settings_file": str(cfg.settings_file),
                **current.to_dict(),
            },
            0,
        )
    if action == "set-default":
        try:
            updated = update_model_settings(
                cfg.settings_file,
                default_model=args.model,
            )
        except ValueError as exc:
            return ({"command": "config", "action": "set-default", "error": str(exc)}, 1)
        return (
            {
                "command": "config",
                "action": "set-default",
                "settings_file": str(cfg.settings_file),
                "message": f"Default model updated to {updated.default_model.qualified}.",
                **updated.to_dict(),
            },
            0,
        )
    if action == "set-fallbacks":
        updated = update_model_settings(
            cfg.settings_file,
            fallback_models=list(args.models),
        )
        return (
            {
                "command": "config",
                "action": "set-fallbacks",
                "settings_file": str(cfg.settings_file),
                "message": f"Updated top-{len(updated.fallback_models)} fallback model(s).",
                **updated.to_dict(),
            },
            0,
        )
    if action == "reset":
        reset = reset_model_settings(cfg.settings_file)
        return (
            {
                "command": "config",
                "action": "reset",
                "settings_file": str(cfg.settings_file),
                "message": f"Reset model settings to default ({reset.default_model.qualified}).",
                **reset.to_dict(),
            },
            0,
        )
    return ({"command": "config", "error": f"Unknown config action: {action}"}, 2)


def _run_api(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    import asyncio
    from .daemon.http_client import OpenCodeClient
    from .daemon.manager import DaemonPool, resolve_opencode_binary
    from .harness.cli_probe import VALIDATION_NOTICE
    from .settings import update_model_settings
    from .tools.delegation.service import DelegationService

    cfg = ServerConfig.from_env()
    action = getattr(args, "api_action", None) or "list"
    json_output = bool(getattr(args, "json_output", False))
    model_id = getattr(args, "model", None)

    async def _exec() -> dict[str, Any]:
        pool = DaemonPool(cfg)
        client = OpenCodeClient(pool)
        service = DelegationService(cfg, pool, client)
        try:
            if action == "list":
                res = await service.manage_provider("list")
                return {"command": "api", "action": "list", **res.model_dump()}

            if not json_output:
                print(VALIDATION_NOTICE)

            mode = getattr(args, "mode", "portal")
            if mode == "cli":
                baseline: frozenset[str] = frozenset()
                try:
                    entries = _build_cli_probe(cfg).auth_list()
                    baseline = frozenset(
                        cid for entry in entries for cid in entry.credential_ids if cid
                    )
                except Exception as exc:
                    return {
                        "command": "api",
                        "action": "add",
                        "ok": False,
                        "error": f"Could not snapshot OpenCode credentials before CLI login: {exc}",
                    }
                if not json_output:
                    print(
                        "Launching OpenCode CLI (`opencode auth login`) so you can add your "
                        "direct API key locally..."
                    )
                binary = resolve_opencode_binary(cfg.opencode_bin)
                subprocess.run([binary, "auth", "login"], check=False)
                res = await service.manage_provider(
                    "verify_cli",
                    provider_id=getattr(args, "provider", None),
                    model_id=model_id,
                    baseline_credential_ids=baseline,
                )
            elif getattr(args, "from_env", None):
                res = await service.manage_provider(
                    "import_env",
                    provider_id=getattr(args, "provider", None),
                    env_var=args.from_env,
                    model_id=model_id,
                )
            else:
                if not json_output:
                    print(
                        "Opening a local-only (127.0.0.1) masked API key form in your browser. "
                        "Your key is sent directly to your local OpenCode harness and never leaves "
                        "your computer."
                    )
                res = await service.manage_provider(
                    "open_portal",
                    wait_timeout_s=float(getattr(args, "timeout", 300)),
                    open_browser=not bool(getattr(args, "no_browser", False)),
                    model_id=model_id,
                )

            payload = {"command": "api", "action": "add", **res.model_dump()}
            if res.ok and res.ask_set_default and res.recommended_default and not json_output:
                rec = res.recommended_default
                qualified = f"{rec.get('provider', '')}/{rec.get('id', '')}".strip("/")
                try:
                    answer = input(
                        f"Model `{qualified}` is now live in OpenCode. "
                        f"Set `{qualified}` as your default delegation model? [y/N]: "
                    ).strip().lower()
                except EOFError:
                    answer = ""
                if answer in {"y", "yes"}:
                    updated = update_model_settings(cfg.settings_file, default_model=rec)
                    payload["default_updated"] = True
                    payload["default_model"] = updated.default_model.to_dict()
                    print(f"Default delegation model set to `{updated.default_model.qualified}`.")
            return payload
        finally:
            await client.close()
            await pool.stop_all()

    payload = asyncio.run(_exec())
    return payload, (0 if payload.get("ok", True) else 1)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-opencode",
        description="Control the AGY OpenCode delegation toggle.",
    )
    parser.add_argument("--json", action="store_true", dest="json_output", default=False)
    subparsers = parser.add_subparsers(dest="command")
    for name, help_text in (
        ("status", "Show delegator state and daemon PID metadata"),
        ("enable", "Turn the OpenCode delegate on"),
        ("disable", "Turn the OpenCode delegate off"),
    ):
        sub = subparsers.add_parser(name, help=help_text)
        sub.add_argument(
            "--json",
            action="store_true",
            dest="json_output",
            default=argparse.SUPPRESS,
        )
    update_parser = subparsers.add_parser(
        "update",
        help="Check for and apply AGY MCP and OpenCode updates",
    )
    update_parser.add_argument(
        "--ui",
        choices=("window", "cli"),
        default="window",
        help="Approval surface (default: desktop window).",
    )
    update_parser.add_argument(
        "--check",
        action="store_true",
        dest="check_only",
        help="Only check versions and report the update plan.",
    )
    update_parser.add_argument(
        "--yes",
        action="store_true",
        dest="assume_yes",
        help="Approve all available updates without prompting.",
    )
    update_parser.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="Preview update actions without mutating installed components.",
    )
    update_parser.add_argument(
        "--component",
        action="append",
        choices=("mcp", "opencode"),
        help="Limit checking/updating to one component (repeatable).",
    )
    update_parser.add_argument(
        "--force-prompt",
        action="store_true",
        dest="force_prompt",
        help="Show approval UI even when all components are up to date.",
    )
    update_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
    )

    config_parser = subparsers.add_parser(
        "config",
        help="Inspect or customize the default model and top-3 fallback alternatives",
    )
    config_parser.add_argument(
        "--json", action="store_true", dest="json_output", default=argparse.SUPPRESS
    )
    config_sub = config_parser.add_subparsers(dest="config_action")
    for sub_name, sub_help in (
        ("show", "Show active default model, top-3 fallbacks, and stored OpenCode path"),
        ("reset", "Reset default model and top-3 fallbacks to built-in defaults"),
    ):
        sp = config_sub.add_parser(sub_name, help=sub_help)
        sp.add_argument("--json", action="store_true", dest="json_output", default=argparse.SUPPRESS)
    set_def = config_sub.add_parser("set-default", help="Set default model (<provider>/<id>)")
    set_def.add_argument("model", help="Model reference such as opencode/deepseek-v4.1-flash-free")
    set_def.add_argument("--json", action="store_true", dest="json_output", default=argparse.SUPPRESS)
    set_fb = config_sub.add_parser("set-fallbacks", help="Set up to 3 fallback models (<provider>/<id>)")
    set_fb.add_argument("models", nargs="+", help="1 to 3 fallback model references in priority order")
    set_fb.add_argument("--json", action="store_true", dest="json_output", default=argparse.SUPPRESS)

    api_parser = subparsers.add_parser(
        "api",
        help="List or add Direct API providers into the OpenCode harness",
    )
    api_parser.add_argument(
        "--json", action="store_true", dest="json_output", default=argparse.SUPPRESS
    )
    api_sub = api_parser.add_subparsers(dest="api_action")
    api_list = api_sub.add_parser("list", help="List available and connected OpenCode providers")
    api_list.add_argument("--json", action="store_true", dest="json_output", default=argparse.SUPPRESS)
    api_add = api_sub.add_parser(
        "add",
        help="Add a direct API key via local 127.0.0.1 masked browser form (or OpenCode CLI)",
    )
    api_add.add_argument(
        "--mode",
        choices=("portal", "cli"),
        default="portal",
        help="Onboarding surface: local 127.0.0.1 masked form ('portal', default) or OpenCode CLI ('cli').",
    )
    api_add.add_argument("--provider", help="Provider ID (for --from-env or --mode cli filtering)")
    api_add.add_argument(
        "--model",
        dest="model",
        help="Model ID to use for the validation test prompt (defaults to the first live model)",
    )
    api_add.add_argument("--from-env", dest="from_env", help="Import key directly from a local env var name")
    api_add.add_argument("--timeout", type=int, default=300, help="Portal wait timeout in seconds (default: 300)")
    api_add.add_argument("--no-browser", action="store_true", dest="no_browser", help="Do not auto-open browser")
    api_add.add_argument("--json", action="store_true", dest="json_output", default=argparse.SUPPRESS)
    return parser


def _emit_update(payload: dict[str, Any], *, json_output: bool) -> None:
    if json_output:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    mode = payload.get("mode")
    if mode == "check":
        print(f"Update check — {payload.get('checked_at', 'unknown')}")
        components = payload.get("components") or []
        if not payload.get("has_updates"):
            print("All checked components are up to date.")
        for item in components:
            component = item.get("component", "?")
            installed = item.get("installed_version") or "unknown"
            latest = item.get("latest_version") or "unknown"
            if item.get("update_available"):
                print(f"  - {component}: {installed} -> {latest} (update available)")
            else:
                print(f"  - {component}: {installed} (up to date)")
            if item.get("error"):
                print(f"      Error: {item['error']}")
        return
    print(f"Update status: {payload.get('overall_status', 'unknown')}")
    if payload.get("error"):
        print(f"Error: {payload['error']}")
    for item in payload.get("results") or []:
        component = item.get("component", "?")
        status = item.get("status", "?")
        previous = item.get("previous_version") or "unknown"
        target = item.get("target_version")
        suffix = f" -> {target}" if target else ""
        print(f"  - {component}: {status} ({previous}{suffix})")
        if item.get("error"):
            print(f"      Error: {item['error']}")
    if payload.get("restart_required"):
        print("Restart the MCP server to finish applying updates.")


def _emit(payload: dict[str, Any], *, json_output: bool) -> None:
    if json_output:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    command = payload.get("command")
    if command == "update":
        _emit_update(payload, json_output=False)
        return
    if command in {"enable", "disable"}:
        print(payload["message"])
        plugin = payload.get("plugin")
        if isinstance(plugin, dict) and not plugin.get("ok"):
            detail = plugin.get("detail") or "agy CLI unavailable"
            print(f"[agy-opencode] plugin {command} skipped/failed: {detail}", file=sys.stderr)
        return
    enabled = "on" if payload["enabled"] else "off"
    print(f"Delegator: {enabled}")
    print(f"State file: {payload['state_file']}")
    print(f"PID file: {payload['pid_file']}")
    print(f"PID: {payload['pid'] if payload['pid'] is not None else 'none'}")
    runtime_dir = payload.get("runtime_dir")
    if runtime_dir:
        print(f"Runtime dir: {runtime_dir}")
    manifests = payload.get("manifests") or []
    if not manifests:
        print("Owner manifests: none")
        return
    print(f"Owner manifests: {len(manifests)}")
    for manifest in manifests:
        started_at = manifest.get("started_at") or "unknown"
        print(f"  MCP PID {manifest.get('mcp_pid')} (started {started_at}):")
        daemons = manifest.get("daemons") or []
        if not daemons:
            print("    (no pooled daemons)")
            continue
        for daemon in daemons:
            port = daemon.get("port")
            port_text = port if port is not None else "none"
            print(
                f"    - opencode PID {daemon.get('opencode_pid')} "
                f"port {port_text} root {daemon.get('canonical_root')}"
            )


def main(argv: Sequence[str] | None = None) -> int:
    """Run the `agy-opencode` CLI."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "status":
        payload = status()
        payload["command"] = "status"
    elif args.command == "enable":
        payload = enable()
        payload["command"] = "enable"
    elif args.command == "disable":
        payload = disable()
        payload["command"] = "disable"
    elif args.command == "update":
        payload, rc = _run_update(args)
        if bool(args.json_output):
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            _emit_update(payload, json_output=False)
        return rc
    elif args.command == "config":
        payload, rc = _run_config(args)
        if bool(args.json_output):
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            if payload.get("error"):
                print(f"error: {payload['error']}", file=sys.stderr)
            else:
                if payload.get("message"):
                    print(payload["message"])
                dm = payload.get("default_model") or {}
                print(f"Default model: {dm.get('provider', '')}/{dm.get('id', '')}")
                fbs = payload.get("fallback_models") or []
                print("Top fallback models:")
                for idx, fb in enumerate(fbs, start=1):
                    label = fb.get("label") or f"{fb.get('provider', '')}/{fb.get('id', '')}"
                    print(f"  {idx}. {label} ({fb.get('provider', '')}/{fb.get('id', '')})")
                loc = payload.get("opencode_location")
                if isinstance(loc, dict) and loc.get("path"):
                    kind = "managed" if loc.get("managed") else "external"
                    print(f"OpenCode binary ({kind}): {loc['path']}")
        return rc
    elif args.command == "api":
        payload, rc = _run_api(args)
        if bool(args.json_output):
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            if payload.get("error"):
                print(f"error: {payload['error']}", file=sys.stderr)
            elif payload.get("action") == "list":
                for p in payload.get("providers") or []:
                    state_txt = "connected" if p.get("connected") else "available"
                    print(f"  - {p.get('name')} [{p.get('id')}] ({state_txt})")
            elif payload.get("message"):
                print(payload["message"])
        return rc
    else:
        parser.print_help()
        return 2
    _emit(payload, json_output=bool(args.json_output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
