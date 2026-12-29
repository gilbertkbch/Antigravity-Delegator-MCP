"""Comprehensive tests for v0.5.0 HarnessAdapter, Direct API onboarding,
customizable model settings, cross-platform managed runtime, CLI, and uninstall safety."""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from agy_opencode_mcp import cli
from agy_opencode_mcp.config import ServerConfig
from agy_opencode_mcp.contract.validate import _default_model_spec
from agy_opencode_mcp.daemon.http_client import OpenCodeClient
from agy_opencode_mcp.daemon.manager import DaemonPool
from agy_opencode_mcp.harness.adapter import CustomProviderSpec, ProviderConnectResult, ProviderInfo
from agy_opencode_mcp.harness.cli_probe import CliResult, OpenCodeCliProbe
from agy_opencode_mcp.harness.opencode import OpenCodeHarnessAdapter
from agy_opencode_mcp.harness.runtime import (
    detect_existing_opencode,
    is_path_inside_managed_dir,
    resolve_npm_platform_package,
)
from agy_opencode_mcp.patcher.checkers import OpenCodeReleaseChecker
from agy_opencode_mcp.server import create_server
from agy_opencode_mcp.settings import (
    DEFAULT_MODEL_REF,
    ModelRef,
    load_settings,
    save_opencode_location,
    update_model_settings,
)
from agy_opencode_mcp.tools.delegation.service import DelegationService


# ---------------------------------------------------------------------------
# 1. Cross-Platform Managed Runtime Package Mapping & Stored Location
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("system", "machine", "musl", "expected"),
    [
        ("win32", "AMD64", None, "@opencode/cli-windows-x64"),
        ("win32", "ARM64", None, "@opencode/cli-windows-arm64"),
        ("darwin", "arm64", None, "@opencode/cli-darwin-arm64"),
        ("darwin", "x86_64", None, "@opencode/cli-darwin-x64"),
        ("linux", "x86_64", False, "@opencode/cli-linux-x64"),
        ("linux", "aarch64", False, "@opencode/cli-linux-arm64"),
        ("linux", "x86_64", True, "@opencode/cli-linux-x64-musl"),
        ("linux", "aarch64", True, "@opencode/cli-linux-arm64-musl"),
    ],
)
def test_resolve_npm_platform_package_cross_platform(
    system: str, machine: str, musl: bool | None, expected: str
) -> None:
    assert resolve_npm_platform_package(system=system, machine=machine, musl=musl) == expected


def test_detect_existing_opencode_prefers_stored_location_and_distinguishes_managed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENCODE_BIN", raising=False)
    managed_dir = tmp_path / "runtime" / "antigravity-delegation-mcp" / "opencode"
    settings_file = tmp_path / "antigravity-delegation-mcp-settings.json"
    external_bin = tmp_path / "external" / "opencode.exe"
    external_bin.parent.mkdir(parents=True)
    external_bin.write_bytes(b"ext")

    save_opencode_location(external_bin, managed=False, version="2.6.7", settings_file=settings_file)
    found = detect_existing_opencode(settings_file=settings_file, managed_dir=managed_dir)
    assert found is not None
    path_str, is_managed = found
    assert Path(path_str) == external_bin.resolve()
    assert is_managed is False
    assert is_path_inside_managed_dir(external_bin, managed_dir) is False

    # Patcher checker resolves the stored location automatically
    monkeypatch.setenv("DELEGATION_SETTINGS_FILE", str(settings_file))
    checker = OpenCodeReleaseChecker()
    assert Path(checker._resolve_binary()) == external_bin.resolve()


# ---------------------------------------------------------------------------
# 2. OpenCodeHarnessAdapter — Direct API Built-in & Custom Providers + Redaction
# ---------------------------------------------------------------------------


def _fake_cli_probe(*auth_ids: str) -> OpenCodeCliProbe:
    """In-memory OpenCodeCliProbe that never spawns a real `opencode` process."""
    entries = [
        {
            "id": pid,
            "name": pid.title(),
            "connections": [
                {"type": "credential", "id": f"cred_{pid}", "label": pid, "method": "key"}
            ],
        }
        for pid in (auth_ids or ("deepseek", "my-gateway"))
    ]

    def runner(argv: Any, timeout_s: float, extra_env: Any, cwd: Any) -> CliResult:
        args = [str(a) for a in argv]
        if args[1:3] == ["auth", "list"]:
            return CliResult(returncode=0, stdout=json.dumps(entries), stderr="")
        if args[1:2] == ["models"]:
            lines = [f"{pid}/model" for pid in (auth_ids or ("deepseek", "my-gateway"))]
            return CliResult(returncode=0, stdout="\n".join(lines) + "\n", stderr="")
        if args[1:2] == ["run"]:
            return CliResult(returncode=0, stdout="OK\n", stderr="> build\n")
        if args[1:3] == ["auth", "logout"]:
            return CliResult(returncode=0, stdout="", stderr="")
        return CliResult(returncode=1, stdout="", stderr="unexpected fake CLI command")

    return OpenCodeCliProbe(lambda: "opencode", runner=runner)


class _FakeClient:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        self.models: list[dict[str, Any]] = [
            {"providerID": "opencode", "modelID": "deepseek-v4.1-flash-free", "name": "DeepSeek Free", "free": True}
        ]
        self.fail_next_connect: str | None = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        directory: Path | None = None,
        json_body: dict[str, Any] | None = None,
        retry_on_disconnect: bool = True,
    ) -> Any:
        self.requests.append((method, path, json_body))
        if path == "/api/integration":
            return [{"id": "deepseek", "name": "DeepSeek", "connections": [], "methods": [{"id": "key"}]}]
        if path.endswith("/connect/key"):
            if self.fail_next_connect:
                raise RuntimeError(self.fail_next_connect)
            pid = path.split("/")[3]
            self.models.append({"providerID": pid, "modelID": f"{pid}-chat", "name": f"{pid} Chat"})
            return {"ok": True}
        if path == "/api/location/reload":
            return {"ok": True}
        return {}

    async def list_models(self, directory: Path | None = None) -> list[dict[str, Any]]:
        return list(self.models)

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_opencode_harness_adapter_connect_builtin_and_redact_secret_on_error(
    tmp_path: Path,
) -> None:
    cfg = ServerConfig.from_env(tmp_path)
    pool = DaemonPool(cfg)
    fake_client = _FakeClient()
    adapter = OpenCodeHarnessAdapter(  # type: ignore[arg-type]
        pool, fake_client, cfg, cli_probe=_fake_cli_probe()
    )

    providers = await adapter.list_providers(directory=tmp_path)
    assert any(p.id == "deepseek" for p in providers)

    secret = "sk-direct-secret-12345"
    res = await adapter.connect_provider_key("deepseek", secret, label="Personal", directory=tmp_path)
    assert res.ok is True
    assert res.ask_set_default is True
    assert res.recommended_default == {"provider": "deepseek", "id": "deepseek-chat"}
    assert secret not in json.dumps(res.to_dict())

    # On failure containing the secret, the error message must redact it completely
    fake_client.fail_next_connect = f"Upstream rejected key {secret} with 401"
    failed = await adapter.connect_provider_key("openai", secret, directory=tmp_path)
    assert failed.ok is False
    assert failed.error is not None
    assert secret not in failed.error
    assert "[REDACTED]" in failed.error


@pytest.mark.asyncio
async def test_opencode_harness_adapter_custom_provider_writes_shared_config_and_backs_up(
    tmp_path: Path,
) -> None:
    cfg = ServerConfig.from_env(tmp_path)
    pool = DaemonPool(cfg)
    fake_client = _FakeClient()
    oc_config = tmp_path / ".config" / "opencode" / "opencode.json"
    oc_config.parent.mkdir(parents=True)
    oc_config.write_text('// existing comment\n{"model": "opencode/deepseek-v4.1-flash-free"}\n', encoding="utf-8")

    adapter = OpenCodeHarnessAdapter(  # type: ignore[arg-type]
        pool, fake_client, cfg, opencode_config_path=oc_config, cli_probe=_fake_cli_probe()
    )
    secret = "sk-custom-endpoint-xyz"
    res = await adapter.configure_custom_provider(
        CustomProviderSpec(
            provider_id="my-gateway",
            name="My Gateway",
            base_url="https://api.example.com/v1",
            api_key=secret,
            model_ids=("custom-coder-1",),
        ),
        directory=tmp_path,
    )
    assert res.ok is True
    assert res.ask_set_default is True
    assert res.recommended_default == {"provider": "my-gateway", "id": "custom-coder-1"}
    assert secret not in json.dumps(res.to_dict())

    written = json.loads(oc_config.read_text(encoding="utf-8"))
    assert written["model"] == "opencode/deepseek-v4.1-flash-free"
    assert written["providers"]["my-gateway"]["options"]["baseURL"] == "https://api.example.com/v1"
    assert "custom-coder-1" in written["providers"]["my-gateway"]["models"]
    backups = list(oc_config.parent.glob("opencode.json.backup-*"))
    assert len(backups) == 1

    # Non-HTTPS remote URL must be rejected cleanly
    bad = await adapter.configure_custom_provider(
        CustomProviderSpec(
            provider_id="insecure",
            name="Bad",
            base_url="http://evil.example.com/v1",
            api_key=secret,
            model_ids=("m1",),
        )
    )
    assert bad.ok is False
    assert "https://" in (bad.error or "")


# ---------------------------------------------------------------------------
# 3. MCP Tools, Hot-Reload Default Model & Portal End-to-End
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_model_settings_tool_hot_reloads_and_surfaces_in_list_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_file = tmp_path / "antigravity-delegation-mcp-settings.json"
    monkeypatch.setenv("DELEGATION_SETTINGS_FILE", str(settings_file))
    monkeypatch.setenv("DELEGATION_STATE_FILE", str(tmp_path / "state.json"))
    cfg = ServerConfig.from_env(tmp_path)
    server = create_server(cfg)

    # Set custom default & top-3 fallbacks via MCP tool
    set_res = await server.call_tool(
        "opencode_model_settings",
        {
            "action": "set",
            "default_model": "deepseek/deepseek-chat",
            "fallback_models": [
                {"provider": "openai", "id": "gpt-4.1", "label": "GPT-4.1"},
                "anthropic/claude-sonnet-4",
                "opencode/muse-ember-1.1-free",
            ],
        },
    )
    assert set_res.is_error is False  # type: ignore[union-attr]
    payload = set_res.structured_content  # type: ignore[union-attr]
    assert payload["default_model"] == {"provider": "deepseek", "id": "deepseek-chat"}
    assert len(payload["fallback_models"]) == 3

    # Hot-reload check: `_default_model_spec` immediately uses the new default without restarting
    resolved = _default_model_spec(None, cfg)
    assert resolved.provider == "deepseek"
    assert resolved.id == "deepseek-chat"

    # Reset restores built-in default
    reset_res = await server.call_tool("opencode_model_settings", {"action": "reset"})
    assert reset_res.is_error is False  # type: ignore[union-attr]
    assert reset_res.structured_content["default_model"] == DEFAULT_MODEL_REF.to_dict()  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_service_manage_provider_import_env_and_verify_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DELEGATION_SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setenv("MY_DIRECT_API_KEY", "sk-env-imported-secret-777")
    cfg = ServerConfig.from_env(tmp_path)
    pool = DaemonPool(cfg)
    fake_client = _FakeClient()
    harness = OpenCodeHarnessAdapter(  # type: ignore[arg-type]
        pool, fake_client, cfg, cli_probe=_fake_cli_probe()
    )
    service = DelegationService(cfg, pool, fake_client, harness=harness)  # type: ignore[arg-type]

    res = await service.manage_provider(
        "import_env",
        provider_id="deepseek",
        env_var="MY_DIRECT_API_KEY",
        directory=str(tmp_path),
    )
    assert res.ok is True
    assert res.ask_set_default is True
    assert res.recommended_default == {"provider": "deepseek", "id": "deepseek-chat"}
    assert "sk-env-imported-secret-777" not in json.dumps(res.model_dump())

    verified = await service.manage_provider("verify_cli", provider_id="deepseek", directory=str(tmp_path))
    assert verified.ok is True
    assert verified.ask_set_default is True

    listed = await service.list_models(directory=str(tmp_path))
    assert listed.default_model == DEFAULT_MODEL_REF.to_dict()
    assert len(listed.fallback_models) == 3


def test_cli_config_commands_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings_file = tmp_path / "antigravity-delegation-mcp-settings.json"
    monkeypatch.setenv("DELEGATION_SETTINGS_FILE", str(settings_file))

    assert cli.main(["config", "set-default", "openai/gpt-4.1", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["default_model"] == {"provider": "openai", "id": "gpt-4.1"}

    assert cli.main(["config", "set-fallbacks", "deepseek/deepseek-chat", "anthropic/claude-sonnet-4", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out["fallback_models"]) == 2

    assert cli.main(["config", "show", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["default_model"] == {"provider": "openai", "id": "gpt-4.1"}

    assert cli.main(["config", "reset", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["default_model"] == DEFAULT_MODEL_REF.to_dict()


def test_uninstall_main_removes_only_managed_opencode_and_settings_preserves_external(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scripts.uninstall as uninstall

    fake_home = tmp_path / "home"
    managed_opencode = fake_home / ".gemini" / "runtime" / "antigravity-delegation-mcp" / "opencode"
    (managed_opencode / "bin").mkdir(parents=True)
    (managed_opencode / "bin" / "opencode.exe").write_bytes(b"managed")

    external_opencode = tmp_path / "user_installed_opencode" / "opencode.exe"
    external_opencode.parent.mkdir(parents=True)
    external_opencode.write_bytes(b"user-owned")

    shared_oc_cfg = fake_home / ".config" / "opencode" / "opencode.json"
    shared_oc_cfg.parent.mkdir(parents=True)
    shared_oc_cfg.write_text('{"providers": {"deepseek": {}}}', encoding="utf-8")

    settings_file = fake_home / ".gemini" / "config" / "antigravity-delegation-mcp-settings.json"
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text(
        json.dumps({"opencode_location": {"path": str(external_opencode), "managed": False}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    rc = uninstall.main([])
    assert rc == 0
    assert not managed_opencode.exists()
    assert not settings_file.exists()
    # User's own OpenCode binary & shared global OpenCode config MUST stay untouched!
    assert external_opencode.is_file()
    assert shared_oc_cfg.is_file()
