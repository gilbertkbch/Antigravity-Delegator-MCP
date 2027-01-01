"""Command-line control for the OpenCode delegation toggle and daemon."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import diagnostics as _diagnostics
from . import installer as _installer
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

    if not dry_run and not bool(getattr(args, "skip_model_setup", False)):
        explicit_model_setup = bool(getattr(args, "configure_models", False))
        should_auto_prompt = (
            not explicit_model_setup
            and not bool(getattr(args, "assume_yes", False))
            and not bool(getattr(args, "json_output", False))
            and result.overall_status in {"updated", "up_to_date"}
            and sys.stdin.isatty()
        )
        if should_auto_prompt:
            from .settings import load_settings

            should_auto_prompt = not load_settings(config.settings_file).has_explicit_default

        if explicit_model_setup or should_auto_prompt:
            from .model_setup import run_model_setup_wizard

            ui_mode = "cli" if getattr(args, "ui", "window") == "cli" else "window"
            proceed = True
            if should_auto_prompt and ui_mode == "cli":
                try:
                    ans = input("Configure default & fallback delegation models now? [y/N] ").strip().lower()
                except EOFError:
                    ans = ""
                proceed = ans in {"y", "yes"}
            if proceed:
                model_res = run_model_setup_wizard(config.settings_file, ui=ui_mode)
                payload["model_setup"] = model_res.to_dict()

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
        raw_models = list(getattr(args, "models", None) or [])
        if getattr(args, "clear", False) or (
            len(raw_models) == 1 and raw_models[0].strip().lower() in {"none", "-"}
        ):
            raw_models = []
        try:
            updated = update_model_settings(
                cfg.settings_file,
                fallback_models=raw_models,
            )
        except ValueError as exc:
            return ({"command": "config", "action": "set-fallbacks", "error": str(exc)}, 1)
        return (
            {
                "command": "config",
                "action": "set-fallbacks",
                "settings_file": str(cfg.settings_file),
                "message": (
                    f"Updated top-{len(updated.fallback_models)} fallback model(s)."
                    if updated.fallback_models
                    else "Cleared fallback models (rate-limit errors will hand back to Antigravity)."
                ),
                **updated.to_dict(),
            },
            0,
        )
    if action == "setup":
        from .model_setup import run_model_setup_wizard

        ui_choice = getattr(args, "ui", "auto") or "auto"
        setup_res = run_model_setup_wizard(cfg.settings_file, ui=ui_choice)
        return (
            {
                "command": "config",
                "action": "setup",
                "settings_file": str(cfg.settings_file),
                "saved": setup_res.saved,
                "skipped": setup_res.skipped,
                "ui": setup_res.ui,
                "message": setup_res.message,
                **load_settings(cfg.settings_file).to_dict(),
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


def run_doctor(*args: Any, **kwargs: Any) -> Any:
    """Lazy indirection so tests can monkeypatch either `cli` or `diagnostics`."""
    return _diagnostics.run_doctor(*args, **kwargs)


def export_diagnostic_bundle(*args: Any, **kwargs: Any) -> Any:
    return _diagnostics.export_diagnostic_bundle(*args, **kwargs)


def format_report_text(*args: Any, **kwargs: Any) -> Any:
    return _diagnostics.format_report_text(*args, **kwargs)


def read_log_tail(*args: Any, **kwargs: Any) -> Any:
    return _diagnostics.read_log_tail(*args, **kwargs)


def _run_doctor(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    config = ServerConfig.from_env()
    directory = Path(args.directory) if getattr(args, "directory", None) else None
    report = run_doctor(
        config,
        directory=directory,
        live=bool(getattr(args, "live", False)),
    )
    payload = report.to_dict()
    payload["command"] = "doctor"
    bundle = getattr(args, "bundle", None)
    rc = 0 if report.ok else 1
    if bundle:
        try:
            bundle_path = export_diagnostic_bundle(report, config, Path(bundle))
        except OSError as exc:
            payload["bundle_error"] = str(exc)
            rc = 1
        else:
            payload["bundle_path"] = str(bundle_path)
    # Stash the text rendering on the namespace so `main` can emit without re-running checks.
    args._report_text = format_report_text(report)
    return payload, rc


def _emit_doctor(
    payload: dict[str, Any], report_text: str, *, json_output: bool
) -> None:
    if json_output:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    print(report_text)
    if payload.get("bundle_path"):
        print(f"Bundle exported: {payload['bundle_path']}")
    if payload.get("bundle_error"):
        print(
            f"error: failed to export bundle: {payload['bundle_error']}",
            file=sys.stderr,
        )


def _run_logs(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    tail = getattr(args, "tail", 100)
    if tail < 0:
        return ({"command": "logs", "error": "--tail must be >= 0"}, 2)
    config = ServerConfig.from_env()
    source = getattr(args, "source", "all")
    if bool(getattr(args, "path_only", False)):
        data = read_log_tail(config, source=source, tail=0)
        return (
            {
                "command": "logs",
                "log_dir": data["log_dir"],
                "source": data["source"],
                "paths": {
                    name: entry["path"] for name, entry in data["logs"].items()
                },
            },
            0,
        )
    data = read_log_tail(config, source=source, tail=tail)
    data["command"] = "logs"
    return data, 0


def _emit_logs(
    payload: dict[str, Any], *, path_only: bool, json_output: bool
) -> None:
    if payload.get("error"):
        if json_output:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(f"error: {payload['error']}", file=sys.stderr)
        return
    if json_output:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    if path_only:
        for path in (payload.get("paths") or {}).values():
            print(path)
        return
    for name, entry in (payload.get("logs") or {}).items():
        print(f"=== {name} ({entry['path']}) ===")
        if not entry.get("exists"):
            print("(missing)")
        elif not entry.get("lines"):
            print("(empty)")
        else:
            for line in entry["lines"]:
                print(line)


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
        "--configure-models",
        action="store_true",
        dest="configure_models",
        help="Open the default & fallback model setup workflow after updating.",
    )
    update_parser.add_argument(
        "--skip-model-setup",
        action="store_true",
        dest="skip_model_setup",
        help="Skip prompting for first-time model configuration during update.",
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
    set_fb = config_sub.add_parser(
        "set-fallbacks", help="Set 0 to 3 fallback models (<provider>/<id>, or --clear / none)"
    )
    set_fb.add_argument(
        "models",
        nargs="*",
        help="0 to 3 fallback model references in priority order (or `none` to clear)",
    )
    set_fb.add_argument(
        "--clear",
        action="store_true",
        help="Clear all fallback models so rate-limit errors hand directly back to Antigravity",
    )
    set_fb.add_argument("--json", action="store_true", dest="json_output", default=argparse.SUPPRESS)
    setup_cmd = config_sub.add_parser(
        "setup",
        help="Interactive setup wizard for default model and 0-3 optional fallback alternatives",
    )
    setup_cmd.add_argument(
        "--ui",
        choices=("auto", "window", "cli"),
        default="auto",
        help="Setup UI mode (default: auto desktop window with CLI fallback).",
    )
    setup_cmd.add_argument("--json", action="store_true", dest="json_output", default=argparse.SUPPRESS)

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Run environment, configuration, and runtime diagnostics",
    )
    doctor_parser.add_argument(
        "--directory",
        default=None,
        help="Target repository/directory to diagnose (default: current directory).",
    )
    doctor_parser.add_argument(
        "--live",
        action="store_true",
        help="Also run a live OpenCode daemon probe.",
    )
    doctor_parser.add_argument(
        "--bundle",
        default=None,
        help="Write a sanitized diagnostic ZIP bundle to this path.",
    )
    doctor_parser.add_argument(
        "--json", action="store_true", dest="json_output", default=argparse.SUPPRESS
    )

    logs_parser = subparsers.add_parser(
        "logs",
        help="Print recent server/daemon log lines",
    )
    logs_parser.add_argument(
        "--source",
        choices=("server", "daemon", "all"),
        default="all",
        help="Which log to read (default: all).",
    )
    logs_parser.add_argument(
        "--tail",
        type=int,
        default=100,
        help="Number of trailing lines to print (default: 100).",
    )
    logs_parser.add_argument(
        "--path",
        action="store_true",
        dest="path_only",
        default=False,
        help="Print only the resolved log file path(s).",
    )
    logs_parser.add_argument(
        "--json", action="store_true", dest="json_output", default=argparse.SUPPRESS
    )

    setup_parser = subparsers.add_parser(
        "setup",
        help="Install or refresh the package runtime, MCP registration, plugin, and skill",
    )
    _installer.add_setup_arguments(setup_parser, standalone=False)
    uninstall_parser = subparsers.add_parser(
        "uninstall",
        help="Uninstall and deregister the MCP server, plugin, skill, and managed runtime",
    )
    _installer.add_uninstall_arguments(uninstall_parser, standalone=False)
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
    model_setup = payload.get("model_setup")
    if isinstance(model_setup, dict) and model_setup.get("message"):
        print(model_setup["message"])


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
    elif args.command == "doctor":
        payload, rc = _run_doctor(args)
        _emit_doctor(
            payload,
            getattr(args, "_report_text", ""),
            json_output=bool(args.json_output),
        )
        return rc
    elif args.command == "logs":
        payload, rc = _run_logs(args)
        _emit_logs(
            payload,
            path_only=bool(args.path_only),
            json_output=bool(args.json_output),
        )
        return rc
    elif args.command == "setup":
        payload, rc = _installer.setup_from_args(args)
        _installer.emit_install_payload(payload, json_output=bool(args.json_output))
        return rc
    elif args.command == "uninstall":
        payload, rc = _installer.uninstall_from_args(args)
        _installer.emit_install_payload(payload, json_output=bool(args.json_output))
        return rc
    else:
        parser.print_help()
        return 2
    _emit(payload, json_output=bool(args.json_output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
