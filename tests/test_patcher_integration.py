"""Integration tests for patcher wiring across config, CLI, server, and launchers.

All network access is stubbed through fake checkers/updaters or patched
``create_default_patcher`` factories so tests never perform real I/O.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import sys
import threading
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agy_opencode_mcp import cli, server, state
from agy_opencode_mcp.config import ServerConfig
from agy_opencode_mcp.patcher.interfaces import (
    DEFAULT_MCP_GITHUB_REPO,
    DEFAULT_MCP_GITHUB_URL,
    DEFAULT_OPENCODE_REGISTRY_URL,
    DEFAULT_SUPPORTED_OPENCODE_VERSION,
    ApprovalDecision,
    ComponentId,
    ComponentPatchResult,
    ComponentVersionStatus,
    PatchProgressObserver,
    UpdatePlan,
    get_supported_opencode_version,
)
from agy_opencode_mcp.patcher.service import (
    PatcherService,
    load_cached_update_plan,
    save_cached_update_plan,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    state_file = tmp_path / "state" / "agy-opencode-state.json"
    pid_dir = tmp_path / "run"
    runtime_dir = tmp_path / "runtime"
    cache_file = tmp_path / "cache" / "updates.json"
    monkeypatch.setenv("DELEGATION_STATE_FILE", str(state_file))
    monkeypatch.setenv("DELEGATION_PID_DIR", str(pid_dir))
    monkeypatch.setenv("DELEGATION_RUNTIME_DIR", str(runtime_dir))
    monkeypatch.setenv("DELEGATION_UPDATE_CACHE_FILE", str(cache_file))
    monkeypatch.setenv("DELEGATION_AUTO_CHECK_UPDATES", "0")
    monkeypatch.setenv("OPENCODE_AUTO_SERVE", "0")
    monkeypatch.delenv("DELEGATION_DELEGATOR_STATE_FILE", raising=False)
    monkeypatch.delenv("OPENCODE_DELEGATOR_STATE_FILE", raising=False)
    monkeypatch.delenv("DELEGATION_SUPPORTED_OPENCODE_VERSION", raising=False)
    return {
        "state_file": state_file,
        "pid_dir": pid_dir,
        "runtime_dir": runtime_dir,
        "cache_file": cache_file,
    }


def _status(
    component: ComponentId,
    *,
    installed: str,
    latest: str,
    update: bool,
    source: str = "test",
) -> ComponentVersionStatus:
    return ComponentVersionStatus(
        component=component,
        installed_version=installed,
        latest_version=latest,
        update_available=update,
        source=source,
        release_url=f"{DEFAULT_MCP_GITHUB_URL}/releases/tag/v{latest}" if component == "mcp" else None,
    )


def _both_statuses(
    *, mcp_update: bool = True, opencode_update: bool = True
) -> dict[ComponentId, ComponentVersionStatus]:
    return {
        "mcp": _status(
            "mcp",
            installed="0.4.0",
            latest="0.5.0" if mcp_update else "0.4.0",
            update=mcp_update,
            source="github_release",
        ),
        "opencode": _status(
            "opencode",
            installed="2.6.7",
            latest="2.7.0" if opencode_update else "2.6.7",
            update=opencode_update,
            source="supported_version",
        ),
    }


class _RecordingChecker:
    def __init__(
        self,
        status: ComponentVersionStatus,
        calls: list[tuple[ComponentId, int]] | None = None,
    ) -> None:
        self._status = status
        self._calls = calls

    @property
    def component(self) -> ComponentId:
        return self._status.component

    def check(self) -> ComponentVersionStatus:
        if self._calls is not None:
            self._calls.append((self.component, threading.get_ident()))
        return self._status


class _RecordingUpdater:
    def __init__(
        self,
        component: ComponentId,
        *,
        fail_with: str | None = None,
        restart_required: bool = False,
        on_apply: Any | None = None,
    ) -> None:
        self._component = component
        self._fail_with = fail_with
        self._restart_required = restart_required
        self._on_apply = on_apply
        self.calls: list[tuple[ComponentVersionStatus, bool]] = []

    @property
    def component(self) -> ComponentId:
        return self._component

    def apply(
        self,
        status: ComponentVersionStatus,
        *,
        dry_run: bool = False,
        observer: PatchProgressObserver | None = None,
    ) -> ComponentPatchResult:
        self.calls.append((status, dry_run))
        if observer is not None:
            observer.on_event(self._component, "apply", f"dry_run={dry_run}")
        if self._on_apply is not None:
            self._on_apply(status, dry_run)
        if dry_run:
            return ComponentPatchResult(
                component=self._component,
                previous_version=status.installed_version,
                target_version=status.latest_version,
                new_version=status.installed_version,
                status="dry_run",
                steps=("preview",),
                restart_required=False,
            )
        if self._fail_with is not None:
            return ComponentPatchResult(
                component=self._component,
                previous_version=status.installed_version,
                target_version=status.latest_version,
                new_version=status.installed_version,
                status="failed",
                steps=("attempted",),
                restart_required=False,
                error=self._fail_with,
            )
        return ComponentPatchResult(
            component=self._component,
            previous_version=status.installed_version,
            target_version=status.latest_version,
            new_version=status.latest_version,
            status="updated",
            steps=("updated",),
            restart_required=self._restart_required,
        )


def _real_service(
    statuses: dict[ComponentId, ComponentVersionStatus],
    *,
    fail: dict[ComponentId, str] | None = None,
    restart: dict[ComponentId, bool] | None = None,
    checks: list[tuple[ComponentId, int]] | None = None,
    on_apply: dict[ComponentId, Any] | None = None,
) -> tuple[PatcherService, dict[ComponentId, _RecordingUpdater]]:
    fail = fail or {}
    restart = restart or {}
    on_apply = on_apply or {}
    updaters: dict[ComponentId, _RecordingUpdater] = {
        component: _RecordingUpdater(
            component,
            fail_with=fail.get(component),
            restart_required=bool(restart.get(component, False)),
            on_apply=on_apply.get(component),
        )
        for component in ("mcp", "opencode")
    }
    service = PatcherService(
        checkers={component: _RecordingChecker(status, checks) for component, status in statuses.items()},
        updaters=updaters,
    )
    return service, updaters


def _load_script(name: str, rel_path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Config and contract
# ---------------------------------------------------------------------------


def test_config_patcher_fields_defaults_and_env_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "DELEGATION_MCP_GITHUB_REPO",
        "DELEGATION_OPENCODE_REGISTRY_URL",
        "DELEGATION_SUPPORTED_OPENCODE_VERSION",
        "DELEGATION_AUTO_CHECK_UPDATES",
        "DELEGATION_UPDATE_CHECK_INTERVAL_S",
        "DELEGATION_UPDATE_CACHE_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    cfg = ServerConfig.from_env(tmp_path)
    assert cfg.mcp_github_repo == DEFAULT_MCP_GITHUB_REPO
    assert cfg.opencode_registry_url == DEFAULT_OPENCODE_REGISTRY_URL
    assert cfg.supported_opencode_version == DEFAULT_SUPPORTED_OPENCODE_VERSION
    assert cfg.supported_opencode_version == get_supported_opencode_version(tmp_path)
    assert cfg.auto_check_updates is True
    assert cfg.update_check_interval_s == 86400
    assert cfg.update_cache_file == Path.home() / ".gemini" / "config" / "antigravity-delegation-mcp-updates.json"

    custom_cache = tmp_path / "custom" / "cache.json"
    monkeypatch.setenv("DELEGATION_MCP_GITHUB_REPO", "example/repo")
    monkeypatch.setenv("DELEGATION_OPENCODE_REGISTRY_URL", "https://registry.example/opencode")
    monkeypatch.setenv("DELEGATION_SUPPORTED_OPENCODE_VERSION", "2.7.0")
    monkeypatch.setenv("DELEGATION_AUTO_CHECK_UPDATES", "false")
    monkeypatch.setenv("DELEGATION_UPDATE_CHECK_INTERVAL_S", "120")
    monkeypatch.setenv("DELEGATION_UPDATE_CACHE_FILE", str(custom_cache))
    overridden = ServerConfig.from_env(tmp_path)
    assert overridden.mcp_github_repo == "example/repo"
    assert overridden.opencode_registry_url == "https://registry.example/opencode"
    assert overridden.supported_opencode_version == "2.7.0"
    assert overridden.auto_check_updates is False
    assert overridden.update_check_interval_s == 120
    assert overridden.update_cache_file == custom_cache


def test_server_control_result_accepts_optional_updates_available() -> None:
    from agy_opencode_mcp.contract.models import DaemonStatus, ServerControlResult

    daemon = DaemonStatus(state="stopped")
    base = ServerControlResult(daemon=daemon)
    assert base.updates_available is None

    plan = UpdatePlan(
        checked_at="2026-01-01T00:00:00+00:00",
        components=tuple(_both_statuses().values()),
    )
    with_updates = ServerControlResult(daemon=daemon, updates_available=plan.to_dict())
    assert with_updates.updates_available is not None
    assert with_updates.updates_available["has_updates"] is True
    with pytest.raises(Exception):
        ServerControlResult(daemon=daemon, unexpected="nope")  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# CLI `agy-opencode update`
# ---------------------------------------------------------------------------


def test_cli_build_patcher_passes_current_and_legacy_runtime_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = ServerConfig.from_env(tmp_path)
    legacy_first = tmp_path / "legacy-first"
    legacy_second = tmp_path / "legacy-second"
    monkeypatch.setattr(cli, "legacy_runtime_dirs", lambda: [legacy_first, legacy_second])
    captured: dict[str, Any] = {}

    def fake_create_default_patcher(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(cli, "create_default_patcher", fake_create_default_patcher)
    cli._build_patcher(config)
    assert captured["runtime_dirs"] == (
        config.runtime_dir,
        legacy_first,
        legacy_second,
    )

    # Duplicate legacy entries are dropped while preserving first-seen order.
    monkeypatch.setattr(
        cli,
        "legacy_runtime_dirs",
        lambda: [config.runtime_dir, legacy_first, legacy_first],
    )
    cli._build_patcher(config)
    assert captured["runtime_dirs"] == (config.runtime_dir, legacy_first)


def test_cli_update_check_json_uses_default_patcher_and_saves_cache(
    _isolate_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    checks: list[tuple[ComponentId, int]] = []
    service, updaters = _real_service(_both_statuses(), checks=checks)
    captured: dict[str, Any] = {}

    def fake_create_default_patcher(**kwargs: Any) -> PatcherService:
        captured.update(kwargs)
        return service

    monkeypatch.setattr(cli, "create_default_patcher", fake_create_default_patcher)

    rc = cli.main(["update", "--check", "--json", "--component", "mcp"])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "update"
    assert payload["mode"] == "check"
    assert payload["has_updates"] is True
    assert [item["component"] for item in payload["components"]] == ["mcp"]
    assert checks and all(component == "mcp" for component, _ in checks)
    assert all(not updater.calls for updater in updaters.values())
    assert captured["repo"] == DEFAULT_MCP_GITHUB_REPO
    assert captured["supported_opencode_version"] == DEFAULT_SUPPORTED_OPENCODE_VERSION
    cache = load_cached_update_plan(_isolate_env["cache_file"])
    assert cache is not None
    assert cache.has_updates is True


def test_cli_update_text_check_output(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    service, _ = _real_service(_both_statuses())
    monkeypatch.setattr(cli, "create_default_patcher", lambda **kwargs: service)

    rc = cli.main(["update", "--check"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "Update check" in out
    assert "mcp: 0.4.0 -> 0.5.0" in out
    assert "opencode: 2.6.7 -> 2.7.0" in out


def test_cli_update_yes_dry_run_and_component_selection(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    service, updaters = _real_service(_both_statuses())
    monkeypatch.setattr(cli, "create_default_patcher", lambda **kwargs: service)

    rc = cli.main(["update", "--yes", "--json", "--component", "mcp"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["overall_status"] == "updated"
    assert payload["decision"]["source"] == "auto_flag"
    assert len(updaters["mcp"].calls) == 1
    assert updaters["mcp"].calls[0][1] is False
    assert updaters["opencode"].calls == []

    dry_service, dry_updaters = _real_service(_both_statuses())
    monkeypatch.setattr(cli, "create_default_patcher", lambda **kwargs: dry_service)
    rc = cli.main(["update", "--yes", "--dry-run", "--json"])
    assert rc == 0
    dry_payload = json.loads(capsys.readouterr().out)
    assert dry_payload["overall_status"] == "dry_run"
    assert all(dry for updater in dry_updaters.values() for _, dry in updater.calls)


def test_cli_update_exit_codes_for_up_to_date_declined_and_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # up_to_date -> 0
    service_ok, _ = _real_service(_both_statuses(mcp_update=False, opencode_update=False))
    monkeypatch.setattr(cli, "create_default_patcher", lambda **kwargs: service_ok)
    assert cli.main(["update", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["overall_status"] == "up_to_date"

    # declined through explicit --ui cli -> 0
    service_declined, _ = _real_service(_both_statuses())
    monkeypatch.setattr(cli, "create_default_patcher", lambda **kwargs: service_declined)
    monkeypatch.setattr("builtins.input", lambda prompt="": "c")
    assert cli.main(["update", "--ui", "cli", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["overall_status"] == "declined"

    # partial_failure -> 1
    partial_service, partial_updaters = _real_service(
        _both_statuses(), fail={"mcp": "dirty working tree"}
    )
    monkeypatch.setattr(cli, "create_default_patcher", lambda **kwargs: partial_service)
    assert cli.main(["update", "--yes", "--json"]) == 1
    partial_payload = json.loads(capsys.readouterr().out)
    assert partial_payload["overall_status"] == "partial_failure"
    assert len(partial_updaters["opencode"].calls) == 1

    # failed -> 1
    failed_service, _ = _real_service(
        {"mcp": _status("mcp", installed="0.4.0", latest="0.5.0", update=True)},
        fail={"mcp": "boom"},
    )
    monkeypatch.setattr(cli, "create_default_patcher", lambda **kwargs: failed_service)
    assert cli.main(["update", "--yes", "--json"]) == 1
    failed_payload = json.loads(capsys.readouterr().out)
    assert failed_payload["overall_status"] == "failed"

    # Unhandled patcher exception -> 1 with structured JSON
    class _BoomService:
        def run(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("patched exploded")

    monkeypatch.setattr(cli, "create_default_patcher", lambda **kwargs: _BoomService())
    assert cli.main(["update", "--yes", "--json"]) == 1
    boom_payload = json.loads(capsys.readouterr().out)
    assert boom_payload["overall_status"] == "failed"
    assert "patched exploded" in boom_payload["error"]


def test_cli_update_selects_tk_window_by_default_and_cli_interactor_when_requested(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    service, updaters = _real_service(_both_statuses())
    monkeypatch.setattr(cli, "create_default_patcher", lambda **kwargs: service)
    window_instances: list[Any] = []

    class FakeWindow:
        def __init__(self) -> None:
            self.plans: list[UpdatePlan] = []
            window_instances.append(self)

        def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
            self.plans.append(plan)
            return ApprovalDecision(
                approved=True,
                selected_components=plan.updatable_components,
                reason="approved in fake window",
                source="tk_window",
            )

    monkeypatch.setattr(cli, "TkApprovalWindow", FakeWindow)
    rc = cli.main(["update", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["overall_status"] == "updated"
    assert payload["decision"]["source"] == "tk_window"
    assert len(window_instances) == 1
    assert window_instances[0].plans[0].has_updates is True
    assert all(len(updater.calls) == 1 for updater in updaters.values())

    # Explicit CLI interactor uses stdin and does not instantiate the window.
    cli_service, _ = _real_service(_both_statuses())
    monkeypatch.setattr(cli, "create_default_patcher", lambda **kwargs: cli_service)
    monkeypatch.setattr("builtins.input", lambda prompt="": "mcp")
    rc = cli.main(["update", "--ui", "cli", "--json"])
    assert rc == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["decision"]["source"] == "cli"
    assert [item["component"] for item in cli_payload["results"] if item["status"] == "updated"] == ["mcp"]
    assert len(window_instances) == 1


def test_cli_update_force_prompt_when_up_to_date(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    service, _ = _real_service(_both_statuses(mcp_update=False, opencode_update=False))
    monkeypatch.setattr(cli, "create_default_patcher", lambda **kwargs: service)
    prompted: list[UpdatePlan] = []

    class DeclineWindow:
        def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
            prompted.append(plan)
            return ApprovalDecision(approved=False, selected_components=(), reason="cancel", source="tk_window")

    monkeypatch.setattr(cli, "TkApprovalWindow", DeclineWindow)
    rc = cli.main(["update", "--force-prompt", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["overall_status"] == "up_to_date"
    assert len(prompted) == 1


def test_server_main_dispatches_update_subcommand(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_cli_main(argv: Any) -> int:
        calls.append(list(argv))
        return 0

    monkeypatch.setattr(cli, "main", fake_cli_main)
    server.main(["update", "--check"])
    assert calls == [["update", "--check"]]


# ---------------------------------------------------------------------------
# Root launchers and scripts/patch.py
# ---------------------------------------------------------------------------


def test_scripts_patch_wrapper_invokes_cli_update_and_propagates_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_module = _load_script("agy_patch_script_test", "scripts/patch.py")
    monkeypatch.setattr(patch_module, "_preferred_venv_python", lambda: None)
    calls: list[list[str]] = []
    rc_box = {"rc": 0}

    def fake_cli_main(argv: Any) -> int:
        calls.append(list(argv))
        return rc_box["rc"]

    monkeypatch.setattr(cli, "main", fake_cli_main)

    assert patch_module.main(["--check", "--json"]) == 0
    assert calls == [["update", "--check", "--json"]]
    assert str(ROOT / "src") in sys.path

    rc_box["rc"] = 1
    assert patch_module.main(["--yes"]) == 1
    assert calls[-1] == ["update", "--yes"]


def test_scripts_patch_reexecs_with_venv_python_when_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_module = _load_script("agy_patch_script_reexec_test", "scripts/patch.py")
    fake_python = ROOT / ".venv" / "Scripts" / "python.exe"
    monkeypatch.setattr(patch_module, "_preferred_venv_python", lambda: fake_python)
    recorded: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        recorded.append((list(command), dict(kwargs)))
        return SimpleNamespace(returncode=7)

    monkeypatch.setattr(patch_module.subprocess, "run", fake_run)
    assert patch_module.main(["--dry-run", "--yes"]) == 7
    command, kwargs = recorded[0]
    assert command[0] == str(fake_python)
    assert command[1].endswith("patch.py")
    assert command[2:] == ["--dry-run", "--yes"]
    assert kwargs["env"]["AGY_OPENCODE_PATCH_REEXEC"] == "1"

    win_path = patch_module.venv_python_path(Path("v"), system="win32")
    assert win_path.parts[-2:] == ("Scripts", "python.exe")
    posix_path = patch_module.venv_python_path(Path("v"), system="linux")
    assert posix_path.parts[-2:] == ("bin", "python")


def test_root_launchers_mirror_setup_and_prefer_venv() -> None:
    ps1 = (ROOT / "patch.ps1").read_text(encoding="utf-8")
    assert ".venv\\Scripts\\python.exe" in ps1
    assert "scripts\\patch.py" in ps1
    assert "@args" in ps1 or "@PatchArgs" in ps1
    assert "3, 11" in ps1
    assert "Find-CompatiblePython" in ps1

    sh = (ROOT / "patch.sh").read_text(encoding="utf-8")
    assert sh.startswith("#!/usr/bin/env bash")
    assert ".venv/bin/python" in sh
    assert 'scripts/patch.py' in sh
    assert '"$@"' in sh
    assert "3, 11" in sh
    assert "set -euo pipefail" in sh


# ---------------------------------------------------------------------------
# MCP `opencode_server_control` update integration
# ---------------------------------------------------------------------------


def test_server_build_patcher_passes_current_and_legacy_runtime_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = ServerConfig.from_env(tmp_path)
    legacy_first = tmp_path / "legacy-first"
    legacy_second = tmp_path / "legacy-second"
    monkeypatch.setattr(server, "legacy_runtime_dirs", lambda: [legacy_first, legacy_second])
    captured: list[dict[str, Any]] = []

    def fake_create_default_patcher(**kwargs: Any) -> Any:
        captured.append(dict(kwargs))
        return SimpleNamespace()

    monkeypatch.setattr(server, "create_default_patcher", fake_create_default_patcher)
    server._build_patcher(config)
    server._build_patcher(config, drain_callback=lambda: None, timeout=2.0)
    expected = (config.runtime_dir, legacy_first, legacy_second)
    assert captured[0]["runtime_dirs"] == expected
    assert "drain_callback" not in captured[0]
    assert captured[1]["runtime_dirs"] == expected
    assert callable(captured[1]["drain_callback"])
    assert captured[1]["timeout"] == 2.0

    # Duplicate legacy entries are removed while preserving order.
    monkeypatch.setattr(
        server,
        "legacy_runtime_dirs",
        lambda: [config.runtime_dir, legacy_first, legacy_first],
    )
    server._build_patcher(config)
    assert captured[-1]["runtime_dirs"] == (config.runtime_dir, legacy_first)


def _patch_factory(
    monkeypatch: pytest.MonkeyPatch,
    service_factory: Any,
    captured: dict[str, Any],
) -> None:
    def fake_create_default_patcher(*args: Any, **kwargs: Any) -> Any:
        captured.setdefault("calls", []).append({"args": args, "kwargs": dict(kwargs)})
        captured["kwargs"] = dict(kwargs)
        return service_factory(kwargs)

    monkeypatch.setattr(server, "create_default_patcher", fake_create_default_patcher)


@pytest.mark.asyncio
async def test_mcp_check_updates_runs_in_thread_and_saves_cache(
    tmp_path: Path,
    _isolate_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checks: list[tuple[ComponentId, int]] = []
    service, _ = _real_service(_both_statuses(), checks=checks)
    captured: dict[str, Any] = {}
    _patch_factory(monkeypatch, lambda kwargs: service, captured)
    server_instance = server.create_server(ServerConfig.from_env(tmp_path))
    main_thread = threading.get_ident()

    res = await server_instance.call_tool(
        "opencode_server_control",
        {"action": "check_updates", "components": ["opencode"]},
    )

    assert res.is_error is False  # type: ignore[union-attr]
    payload = res.structured_content  # type: ignore[union-attr]
    assert payload["has_updates"] is True
    assert [item["component"] for item in payload["components"]] == ["opencode"]
    assert checks and checks[0][0] == "opencode"
    assert checks[0][1] != main_thread
    assert captured["kwargs"]["repo"] == DEFAULT_MCP_GITHUB_REPO
    assert captured["kwargs"]["supported_opencode_version"] == DEFAULT_SUPPORTED_OPENCODE_VERSION
    cached = load_cached_update_plan(_isolate_env["cache_file"])
    assert cached is not None
    assert cached.has_updates is True


@pytest.mark.asyncio
async def test_mcp_patch_confirm_auto_approves_with_mcp_confirmed_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, updaters = _real_service(_both_statuses())
    captured: dict[str, Any] = {}
    _patch_factory(monkeypatch, lambda kwargs: service, captured)
    server_instance = server.create_server(ServerConfig.from_env(tmp_path))

    res = await server_instance.call_tool(
        "opencode_server_control",
        {"action": "patch", "confirm": True, "components": ["mcp"]},
    )

    assert res.is_error is False  # type: ignore[union-attr]
    payload = res.structured_content  # type: ignore[union-attr]
    assert payload["overall_status"] == "updated"
    assert payload["decision"]["source"] == "mcp_confirmed"
    assert payload["decision"]["approved"] is True
    assert len(updaters["mcp"].calls) == 1
    assert updaters["opencode"].calls == []
    assert "drain_callback" in captured["kwargs"]
    expected_runtime_dirs = (
        ServerConfig.from_env(tmp_path).runtime_dir,
        *state.legacy_runtime_dirs(),
    )
    assert captured["kwargs"]["runtime_dirs"] == expected_runtime_dirs


@pytest.mark.asyncio
async def test_mcp_patch_elicitation_uses_mcp_elicitation_interactor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, updaters = _real_service(_both_statuses())
    captured: dict[str, Any] = {}
    _patch_factory(monkeypatch, lambda kwargs: service, captured)
    server_instance = server.create_server(ServerConfig.from_env(tmp_path))

    calls: list[dict[str, Any]] = []

    class FakeContext:
        async def elicit_form(self, **kwargs: Any) -> Any:
            calls.append(kwargs)
            return SimpleNamespace(
                action="accept",
                content={"mcp": True, "opencode": False},
            )

    res = await server_instance.call_tool(
        "opencode_server_control",
        {"action": "patch", "ui": "elicitation"},
        FakeContext(),
    )

    assert res.is_error is False  # type: ignore[union-attr]
    payload = res.structured_content  # type: ignore[union-attr]
    assert payload["overall_status"] == "updated"
    assert payload["decision"]["source"] == "mcp_elicitation"
    assert payload["decision"]["selected_components"] == ["mcp"]
    assert len(calls) == 1
    assert len(updaters["mcp"].calls) == 1
    assert updaters["opencode"].calls == []


@pytest.mark.asyncio
async def test_mcp_patch_auto_with_elicitation_capable_ctx_uses_elicitation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = _real_service(_both_statuses())
    captured: dict[str, Any] = {}
    _patch_factory(monkeypatch, lambda kwargs: service, captured)
    server_instance = server.create_server(ServerConfig.from_env(tmp_path))
    called: list[bool] = []

    class FakeContext:
        async def elicit_form(self, **kwargs: Any) -> Any:
            called.append(True)
            return SimpleNamespace(action="decline")

    res = await server_instance.call_tool(
        "opencode_server_control",
        {"action": "patch", "ui": "auto"},
        FakeContext(),
    )
    assert res.is_error is False  # type: ignore[union-attr]
    payload = res.structured_content  # type: ignore[union-attr]
    assert payload["overall_status"] == "declined"
    assert payload["decision"]["source"] == "mcp_elicitation"
    assert called == [True]


@pytest.mark.asyncio
async def test_mcp_patch_auto_without_elicitation_returns_needs_approval_plan(
    tmp_path: Path,
    _isolate_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, updaters = _real_service(_both_statuses())
    captured: dict[str, Any] = {}
    _patch_factory(monkeypatch, lambda kwargs: service, captured)
    server_instance = server.create_server(ServerConfig.from_env(tmp_path))

    res = await server_instance.call_tool(
        "opencode_server_control",
        {"action": "patch", "ui": "auto"},
    )

    assert res.is_error is False  # type: ignore[union-attr]
    payload = res.structured_content  # type: ignore[union-attr]
    assert payload["needs_approval"] is True
    assert payload["plan"]["has_updates"] is True
    assert {item["component"] for item in payload["plan"]["components"]} == {"mcp", "opencode"}
    assert all(not updater.calls for updater in updaters.values())
    cached = load_cached_update_plan(_isolate_env["cache_file"])
    assert cached is not None and cached.has_updates is True


@pytest.mark.asyncio
async def test_mcp_patch_window_uses_tk_interactor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, updaters = _real_service(_both_statuses())
    captured: dict[str, Any] = {}
    _patch_factory(monkeypatch, lambda kwargs: service, captured)
    server_instance = server.create_server(ServerConfig.from_env(tmp_path))
    instances: list[Any] = []

    class FakeTkWindow:
        def __init__(self) -> None:
            self.plans: list[UpdatePlan] = []
            instances.append(self)

        def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
            self.plans.append(plan)
            return ApprovalDecision(
                approved=True,
                selected_components=plan.updatable_components,
                reason="approved window",
                source="tk_window",
            )

    monkeypatch.setattr(server, "TkApprovalWindow", FakeTkWindow)
    res = await server_instance.call_tool(
        "opencode_server_control",
        {"action": "patch", "ui": "window"},
    )

    assert res.is_error is False  # type: ignore[union-attr]
    payload = res.structured_content  # type: ignore[union-attr]
    assert payload["overall_status"] == "updated"
    assert payload["decision"]["source"] == "tk_window"
    assert len(instances) == 1
    assert instances[0].plans[0].has_updates is True
    assert all(len(updater.calls) == 1 for updater in updaters.values())


@pytest.mark.asyncio
async def test_mcp_patch_failure_sets_is_error_and_partial_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = _real_service(_both_statuses(), fail={"mcp": "dirty worktree"})
    captured: dict[str, Any] = {}
    _patch_factory(monkeypatch, lambda kwargs: service, captured)
    server_instance = server.create_server(ServerConfig.from_env(tmp_path))

    res = await server_instance.call_tool(
        "opencode_server_control",
        {"action": "patch", "confirm": True},
    )

    assert res.is_error is True  # type: ignore[union-attr]
    payload = res.structured_content  # type: ignore[union-attr]
    assert payload["overall_status"] == "partial_failure"
    by_component = {item["component"]: item for item in payload["results"]}
    assert by_component["mcp"]["status"] == "failed"
    assert by_component["opencode"]["status"] == "updated"


@pytest.mark.asyncio
async def test_mcp_patch_drains_in_process_daemons_before_opencode_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    captured: dict[str, Any] = {}

    def on_opencode_apply(status: ComponentVersionStatus, dry_run: bool) -> None:
        events.append("updater_apply_start")
        drain = captured["kwargs"].get("drain_callback")
        assert callable(drain)
        outcome = drain()
        if inspect.isawaitable(outcome):
            raise AssertionError("drain callback should complete synchronously from worker thread")
        events.append("updater_apply_end")

    service, _ = _real_service(
        _both_statuses(mcp_update=False, opencode_update=True),
        on_apply={"opencode": on_opencode_apply},
    )
    _patch_factory(monkeypatch, lambda kwargs: service, captured)
    server_instance = server.create_server(ServerConfig.from_env(tmp_path))

    async with server_instance._lowlevel_server.lifespan(  # type: ignore[attr-defined]
        server_instance._lowlevel_server
    ) as app:
        async def fake_wait(timeout_s: float | None = None, *, poll_interval_s: float = 0.05) -> bool:
            events.append("wait_until_idle")
            return True

        async def fake_stop_all() -> None:
            events.append("stop_all")

        app.daemon.wait_until_idle = fake_wait  # type: ignore[method-assign]
        app.daemon.stop_all = fake_stop_all  # type: ignore[method-assign]
        res = await server_instance.call_tool(
            "opencode_server_control",
            {"action": "patch", "confirm": True, "components": ["opencode"]},
        )

    assert res.is_error is False  # type: ignore[union-attr]
    payload = res.structured_content  # type: ignore[union-attr]
    assert payload["overall_status"] == "updated"
    assert events[:4] == [
        "updater_apply_start",
        "wait_until_idle",
        "stop_all",
        "updater_apply_end",
    ]
    # Lifespan shutdown also calls daemon.stop_all().
    assert events[4:] == ["stop_all"]


@pytest.mark.asyncio
async def test_mcp_status_includes_cached_updates_only_when_available(
    tmp_path: Path,
    _isolate_env: dict[str, Path],
) -> None:
    cache_file = _isolate_env["cache_file"]
    updates_plan = UpdatePlan(
        checked_at="2026-01-01T00:00:00+00:00",
        components=tuple(_both_statuses().values()),
    )
    save_cached_update_plan(updates_plan, cache_file)
    server_instance = server.create_server(ServerConfig.from_env(tmp_path))

    async with server_instance._lowlevel_server.lifespan(  # type: ignore[attr-defined]
        server_instance._lowlevel_server
    ):
        res = await server_instance.call_tool("opencode_server_control", {"action": "status"})
        assert res.is_error is False  # type: ignore[union-attr]
        payload = res.structured_content  # type: ignore[union-attr]
        assert payload["updates_available"] is not None
        assert payload["updates_available"]["has_updates"] is True
        assert [item["component"] for item in payload["updates_available"]["components"]] == [
            "mcp",
            "opencode",
        ]

        no_update_plan = UpdatePlan(
            checked_at="2026-01-02T00:00:00+00:00",
            components=tuple(
                _both_statuses(mcp_update=False, opencode_update=False).values()
            ),
        )
        save_cached_update_plan(no_update_plan, cache_file)
        res2 = await server_instance.call_tool("opencode_server_control", {"action": "status"})
        assert res2.is_error is False  # type: ignore[union-attr]
        assert res2.structured_content["updates_available"] is None  # type: ignore[union-attr]

        cache_file.unlink()
        res3 = await server_instance.call_tool("opencode_server_control", {"action": "status"})
        assert res3.is_error is False  # type: ignore[union-attr]
        assert res3.structured_content["updates_available"] is None  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_lifespan_startup_update_check_is_nonblocking_saves_cache_and_clears_task(
    tmp_path: Path,
    _isolate_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DELEGATION_AUTO_CHECK_UPDATES", "1")
    gate = threading.Event()
    check_started = threading.Event()
    service, _ = _real_service(_both_statuses())
    original_check = service.check_for_updates

    def blocking_check(*args: Any, **kwargs: Any) -> UpdatePlan:
        check_started.set()
        gate.wait(2.0)
        return original_check(*args, **kwargs)

    service.check_for_updates = blocking_check  # type: ignore[method-assign]
    window_instances: list[Any] = []

    def fail_window(*args: Any, **kwargs: Any) -> Any:
        window_instances.append(True)
        raise AssertionError("startup check must never open a window")

    monkeypatch.setattr(server, "TkApprovalWindow", fail_window)
    _patch_factory(monkeypatch, lambda kwargs: service, {})
    server_instance = server.create_server(ServerConfig.from_env(tmp_path))

    started = time.monotonic()
    async with server_instance._lowlevel_server.lifespan(  # type: ignore[attr-defined]
        server_instance._lowlevel_server
    ):
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        task = server_instance._update_check_task
        assert task is not None
        assert not task.done()
        await asyncio.to_thread(check_started.wait, 2.0)
        assert check_started.is_set()
        gate.set()
        await asyncio.wait_for(task, timeout=3.0)
        cached = load_cached_update_plan(_isolate_env["cache_file"])
        assert cached is not None
        assert cached.has_updates is True
        assert window_instances == []

    assert server_instance._update_check_task is None


@pytest.mark.asyncio
async def test_lifespan_startup_check_skipped_when_disabled_or_cache_fresh(
    tmp_path: Path,
    _isolate_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Disabled via env (fixture default) -> no task.
    server_disabled = server.create_server(ServerConfig.from_env(tmp_path))
    async with server_disabled._lowlevel_server.lifespan(  # type: ignore[attr-defined]
        server_disabled._lowlevel_server
    ):
        assert server_disabled._update_check_task is None

    # Enabled but cache fresh -> no task.
    monkeypatch.setenv("DELEGATION_AUTO_CHECK_UPDATES", "1")
    fresh_plan = UpdatePlan(
        checked_at=datetime.now(timezone.utc).isoformat(),
        components=tuple(_both_statuses().values()),
    )
    save_cached_update_plan(fresh_plan, _isolate_env["cache_file"])
    server_fresh = server.create_server(ServerConfig.from_env(tmp_path))
    async with server_fresh._lowlevel_server.lifespan(  # type: ignore[attr-defined]
        server_fresh._lowlevel_server
    ):
        assert server_fresh._update_check_task is None


@pytest.mark.asyncio
async def test_lifespan_startup_check_errors_are_swallowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DELEGATION_AUTO_CHECK_UPDATES", "1")

    def exploding_factory(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("no network available")

    monkeypatch.setattr(server, "create_default_patcher", exploding_factory)
    server_instance = server.create_server(ServerConfig.from_env(tmp_path))
    async with server_instance._lowlevel_server.lifespan(  # type: ignore[attr-defined]
        server_instance._lowlevel_server
    ):
        task = server_instance._update_check_task
        assert task is not None
        await asyncio.wait_for(task, timeout=2.0)
        assert task.exception() is None


# ---------------------------------------------------------------------------
# Canonical project URLs
# ---------------------------------------------------------------------------


def test_pyproject_declares_canonical_github_urls() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    urls = data["project"]["urls"]
    assert urls["Homepage"] == "https://github.com/gilbertkbch/Antigravity-Delegator-MCP"
    assert urls["Repository"] == "https://github.com/gilbertkbch/Antigravity-Delegator-MCP"
    assert urls["Issues"] == "https://github.com/gilbertkbch/Antigravity-Delegator-MCP/issues"
    assert DEFAULT_MCP_GITHUB_REPO == "gilbertkbch/Antigravity-Delegator-MCP"
    assert DEFAULT_MCP_GITHUB_URL == "https://github.com/gilbertkbch/Antigravity-Delegator-MCP"
