"""Spec tests for direct API key validation (receipt check + live test prompt).

Every test uses an injected fake `CliRunner` or a fake service; no test spawns
a real `opencode` process.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agy_opencode_mcp import cli
from agy_opencode_mcp.config import ServerConfig
from agy_opencode_mcp.contract.models import ProviderManageResult
from agy_opencode_mcp.daemon.manager import DaemonPool
from agy_opencode_mcp.harness import portal as portal_mod
from agy_opencode_mcp.harness.adapter import CustomProviderSpec, ProviderConnectResult
from agy_opencode_mcp.harness.cli_probe import (
    TEST_PROMPT,
    VALIDATION_NOTICE,
    AuthEntry,
    CliProbeError,
    CliResult,
    OpenCodeCliProbe,
)
from agy_opencode_mcp.harness.opencode import OpenCodeHarnessAdapter
from agy_opencode_mcp.tools.delegation.service import DelegationService


class FakeCliRunner:
    """In-memory `CliRunner` supporting auth list/models/run/logout."""

    def __init__(
        self,
        *,
        auth: dict[str, list[str]] | None = None,
        models: list[str] | None = None,
        run_results: CliResult | list[CliResult] | None = None,
    ) -> None:
        self.auth: dict[str, list[str]] = {k: list(v) for k, v in (auth or {}).items()}
        self.models = list(models or [])
        self.run_results = (
            list(run_results)
            if isinstance(run_results, list)
            else [
                run_results
                or CliResult(returncode=0, stdout="OK\n", stderr="> build deepseek-chat\n")
            ]
        )
        self.calls: list[dict[str, Any]] = []
        self.logouts: list[tuple[str, str]] = []
        self.auth_result: CliResult | None = None
        self.run_exception: Exception | None = None

    def __call__(
        self,
        argv: Any,
        timeout_s: float,
        extra_env: Any,
        cwd: Any,
    ) -> CliResult:
        args = [str(a) for a in argv]
        self.calls.append(
            {
                "args": args,
                "timeout_s": timeout_s,
                "extra_env": dict(extra_env) if extra_env is not None else None,
                "cwd": cwd,
            }
        )
        if args[1:3] == ["auth", "list"]:
            if self.auth_result is not None:
                return self.auth_result
            payload = [
                {
                    "id": pid,
                    "name": pid.title(),
                    "connections": [
                        {
                            "type": "credential",
                            "id": cid,
                            "label": pid,
                            "method": "key",
                        }
                        for cid in cids
                    ],
                }
                for pid, cids in self.auth.items()
            ]
            return CliResult(returncode=0, stdout=json.dumps(payload) + "\n", stderr="")
        if args[1:2] == ["models"]:
            text = "\n".join(self.models) + ("\n" if self.models else "")
            return CliResult(returncode=0, stdout=text, stderr="")
        if args[1:2] == ["run"]:
            if self.run_exception is not None:
                raise self.run_exception
            if len(self.run_results) > 1:
                return self.run_results.pop(0)
            return self.run_results[0]
        if args[1:3] == ["auth", "logout"]:
            pid, cid = args[3], args[4]
            self.logouts.append((pid, cid))
            if pid in self.auth and cid in self.auth[pid]:
                self.auth[pid].remove(cid)
            return CliResult(returncode=0, stdout="", stderr="")
        return CliResult(returncode=1, stdout="", stderr=f"unexpected command: {args}")


class FakeClient:
    def __init__(
        self,
        runner: FakeCliRunner,
        *,
        add_auth_on_connect: bool = True,
        models: list[dict[str, Any]] | None = None,
    ) -> None:
        self.runner = runner
        self.add_auth_on_connect = add_auth_on_connect
        self.models = list(
            models
            if models is not None
            else [{"providerID": "opencode", "modelID": "free", "name": "Free"}]
        )
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        self.reloads = 0

    async def _request(
        self,
        method: str,
        path: str,
        *,
        directory: Path | None = None,
        json_body: dict[str, Any] | None = None,
        retry_on_disconnect: bool = True,
    ) -> Any:
        self.requests.append(
            (method, path, dict(json_body) if isinstance(json_body, dict) else None)
        )
        if path == "/api/integration":
            return []
        if path.endswith("/connect/key"):
            pid = path.split("/")[3]
            if self.add_auth_on_connect:
                self.runner.auth.setdefault(pid, []).append(f"cred_new_{pid}")
            self.models.append(
                {"providerID": pid, "modelID": f"{pid}-chat", "name": f"{pid} chat"}
            )
            return {"ok": True}
        if path == "/api/location/reload":
            self.reloads += 1
            return {"ok": True}
        return {}

    async def list_models(self, directory: Path | None = None) -> list[dict[str, Any]]:
        return list(self.models)

    async def close(self) -> None:
        return None


def _adapter(
    tmp_path: Path,
    runner: FakeCliRunner,
    *,
    client: FakeClient | None = None,
    config_path: Path | None = None,
    run_timeout_s: float = 90.0,
) -> tuple[OpenCodeHarnessAdapter, FakeClient]:
    cfg = ServerConfig.from_env(tmp_path)
    pool = DaemonPool(cfg)
    fake_client = client or FakeClient(runner)
    probe = OpenCodeCliProbe(
        lambda: "opencode.exe",
        runner=runner,
        run_timeout_s=run_timeout_s,
    )
    adapter = OpenCodeHarnessAdapter(
        pool,
        fake_client,  # type: ignore[arg-type]
        cfg,
        opencode_config_path=config_path,
        cli_probe=probe,
    )
    return adapter, fake_client


# ---------------------------------------------------------------------------
# 1. OpenCodeCliProbe primitives
# ---------------------------------------------------------------------------


def test_test_prompt_runs_in_fresh_temp_cwd_with_archived_standalone_prompt() -> None:
    seen: dict[str, Any] = {}

    def runner(argv: Any, timeout_s: float, extra_env: Any, cwd: Any) -> CliResult:
        seen["argv"] = [str(a) for a in argv]
        seen["timeout_s"] = timeout_s
        seen["extra_env"] = extra_env
        seen["cwd"] = cwd
        assert Path(cwd).is_dir()
        assert Path(cwd).name.startswith("agy-opencode-keytest-")
        return CliResult(
            returncode=0,
            stdout="\x1b[32mOK\x1b[0m\n",
            stderr="> build \x1b[2mdeepseek-chat\x1b[0m\n",
        )

    probe = OpenCodeCliProbe(
        lambda: "opencode.exe",
        runner=runner,
        extra_env={"OPENCODE_CONFIG": "C:/custom.json"},
        run_timeout_s=12.5,
    )
    res = probe.test_prompt("deepseek", "deepseek-chat")
    assert res.ok is True
    assert res.reply == "OK"
    assert res.exact_match is True
    assert res.error is None
    assert res.provider == "deepseek"
    assert res.model == "deepseek-chat"
    assert seen["argv"] == [
        "opencode.exe",
        "run",
        "--archived",
        "--standalone",
        "-m",
        "deepseek/deepseek-chat",
        TEST_PROMPT,
    ]
    assert TEST_PROMPT == "Reply with exactly: OK"
    assert seen["timeout_s"] == 12.5
    assert seen["extra_env"] == {"OPENCODE_CONFIG": "C:/custom.json"}
    assert not Path(seen["cwd"]).exists()


def test_test_prompt_exact_match_is_informational_and_empty_stdout_is_invalid() -> None:
    def ok_but_not_exact(argv: Any, timeout_s: float, extra_env: Any, cwd: Any) -> CliResult:
        return CliResult(returncode=0, stdout="OKAY\n", stderr="")

    res = OpenCodeCliProbe(lambda: "opencode.exe", runner=ok_but_not_exact).test_prompt(
        "deepseek", "deepseek-chat"
    )
    assert res.ok is True
    assert res.exact_match is False
    assert res.reply == "OKAY"

    def empty_stdout(argv: Any, timeout_s: float, extra_env: Any, cwd: Any) -> CliResult:
        return CliResult(returncode=0, stdout="", stderr="")

    empty = OpenCodeCliProbe(lambda: "opencode.exe", runner=empty_stdout).test_prompt(
        "deepseek", "deepseek-chat"
    )
    assert empty.ok is False
    assert empty.error == "exit code 0"


def test_test_prompt_error_precedence_redaction_and_timeout_retrying_line() -> None:
    secret = "sk-probe-secret-98765"

    def run_with(result: CliResult, run_timeout_s: float = 45.0) -> Any:
        probe = OpenCodeCliProbe(
            lambda: "opencode.exe",
            runner=lambda argv, timeout_s, extra_env, cwd: result,
            run_timeout_s=run_timeout_s,
        )
        return probe.test_prompt("deepseek", "deepseek-chat", secret=secret)

    unauthorized = run_with(
        CliResult(
            returncode=1,
            stdout="",
            stderr=(
                "\x1b[31mError: Provider request failed with HTTP 401: "
                f"Unauthorized {secret}\x1b[0m\n"
                "! retrying (attempt 2): Can't reach host\n"
            ),
        )
    )
    assert unauthorized.ok is False
    assert unauthorized.error == (
        "Error: Provider request failed with HTTP 401: Unauthorized [REDACTED]"
    )
    assert secret not in unauthorized.error

    retrying_only = run_with(
        CliResult(
            returncode=1,
            stdout="",
            stderr="\x1b[33m! retrying (attempt 2): Can't reach host\x1b[0m\n",
        )
    )
    assert retrying_only.ok is False
    assert retrying_only.error == "! retrying (attempt 2): Can't reach host"

    plain_stderr = run_with(CliResult(returncode=2, stdout="", stderr="\nboom\n"))
    assert plain_stderr.ok is False
    assert plain_stderr.error == "boom"

    exit_only = run_with(CliResult(returncode=2, stdout="", stderr=""))
    assert exit_only.ok is False
    assert exit_only.error == "exit code 2"

    timed_out = run_with(
        CliResult(
            returncode=None,
            stdout="",
            stderr=(
                "! retrying (attempt 3): Can't reach api.example.com "
                f"(key={secret})\n"
            ),
            timed_out=True,
        )
    )
    assert timed_out.ok is False
    assert timed_out.error is not None
    assert timed_out.error.startswith("Test prompt timed out after 45s")
    assert "! retrying (attempt 3)" in timed_out.error
    assert secret not in timed_out.error
    assert "[REDACTED]" in timed_out.error


def test_auth_list_list_models_logout_and_cli_probe_errors() -> None:
    runner = FakeCliRunner(
        auth={"deepseek": ["cred_1", "cred_2"]},
        models=[
            "deepseek/deepseek-chat",
            "openai/gpt-4.1",
            "deepseek/deepseek-reasoner",
        ],
    )
    probe = OpenCodeCliProbe(lambda: "opencode.exe", runner=runner)
    entries = probe.auth_list()
    assert entries == [
        AuthEntry(id="deepseek", name="Deepseek", credential_ids=("cred_1", "cred_2"))
    ]
    assert probe.list_models("deepseek") == [
        ("deepseek", "deepseek-chat"),
        ("deepseek", "deepseek-reasoner"),
    ]
    assert probe.logout("deepseek", "cred_2") is True
    assert runner.logouts == [("deepseek", "cred_2")]
    assert runner.calls[0]["args"][1:] == [
        "auth",
        "list",
        "--format",
        "json",
        "--standalone",
    ]
    assert runner.calls[1]["args"][1:] == ["models", "--standalone"]
    assert runner.calls[2]["args"][1:] == [
        "auth",
        "logout",
        "deepseek",
        "cred_2",
        "--standalone",
    ]

    bad_exit = FakeCliRunner()
    bad_exit.auth_result = CliResult(returncode=1, stdout="", stderr="cannot run")
    with pytest.raises(CliProbeError):
        OpenCodeCliProbe(lambda: "opencode.exe", runner=bad_exit).auth_list()

    bad_json = FakeCliRunner()
    bad_json.auth_result = CliResult(returncode=0, stdout="not-json", stderr="")
    with pytest.raises(CliProbeError):
        OpenCodeCliProbe(lambda: "opencode.exe", runner=bad_json).auth_list()

    def missing_binary() -> str:
        raise RuntimeError("missing opencode")

    with pytest.raises(CliProbeError):
        OpenCodeCliProbe(missing_binary, runner=FakeCliRunner()).auth_list()


# ---------------------------------------------------------------------------
# 2. Built-in connect_provider_key
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_provider_key_success_confirms_receipt_and_sends_test_prompt(
    tmp_path: Path,
) -> None:
    runner = FakeCliRunner(auth={})
    adapter, client = _adapter(tmp_path, runner)
    secret = "sk-builtin-good-12345"

    res = await adapter.connect_provider_key(
        "deepseek",
        secret,
        label="Work",
        directory=tmp_path,
        model_id="deepseek-reasoner",
    )
    assert res.ok is True
    assert res.ask_set_default is True
    # The recommended default is exactly the model proven by the test prompt.
    assert res.recommended_default == {"provider": "deepseek", "id": "deepseek-reasoner"}
    assert res.added_models == (
        {"provider": "deepseek", "id": "deepseek-chat", "name": "deepseek chat"},
    )
    assert res.auth_confirmed is True
    assert res.validation is not None
    assert res.validation["ok"] is True
    assert res.validation["provider"] == "deepseek"
    assert res.validation["model"] == "deepseek-reasoner"
    assert res.validation["reply"] == "OK"
    assert res.validation["rolled_back"] is False
    assert secret not in json.dumps(res.to_dict())
    assert client.requests[0][1].endswith("/connect/key")
    assert client.requests[0][2] == {"key": secret, "apiKey": secret, "label": "Work"}
    # Auth snapshot happens before POSTing the key; run happens after receipt.
    assert runner.calls[0]["args"][1:3] == ["auth", "list"]
    run_calls = [c for c in runner.calls if c["args"][1:2] == ["run"]]
    assert len(run_calls) == 1
    assert run_calls[0]["args"][-1] == TEST_PROMPT
    assert "deepseek/deepseek-reasoner" in run_calls[0]["args"]
    assert run_calls[0]["cwd"] is not None
    assert not Path(run_calls[0]["cwd"]).exists()


@pytest.mark.asyncio
async def test_connect_provider_key_auth_list_missing_fails_closed(tmp_path: Path) -> None:
    runner = FakeCliRunner(auth={})
    client = FakeClient(runner, add_auth_on_connect=False)
    adapter, _ = _adapter(tmp_path, runner, client=client)

    res = await adapter.connect_provider_key(
        "deepseek",
        "sk-no-receipt",
        directory=tmp_path,
        model_id="deepseek-chat",
    )
    assert res.ok is False
    assert res.ask_set_default is False
    assert res.added_models == ()
    assert res.recommended_default is None
    assert res.auth_confirmed is False
    assert res.validation is not None
    assert res.validation["rolled_back"] is False
    assert res.error == (
        "API key validation failed for `deepseek/deepseek-chat`: "
        "OpenCode auth list did not confirm a credential for provider `deepseek`."
    )
    assert not any(c["args"][1:2] == ["run"] for c in runner.calls)


@pytest.mark.asyncio
async def test_connect_provider_key_pre_add_auth_list_failure_does_not_post(
    tmp_path: Path,
) -> None:
    runner = FakeCliRunner()
    runner.auth_result = CliResult(
        returncode=1,
        stdout="",
        stderr="cannot start opencode",
    )
    adapter, client = _adapter(tmp_path, runner)
    secret = "sk-pre-add-secret"

    res = await adapter.connect_provider_key("deepseek", secret, directory=tmp_path)
    assert res.ok is False
    assert res.auth_confirmed is False
    assert res.ask_set_default is False
    assert res.added_models == ()
    assert res.recommended_default is None
    assert client.requests == []
    assert res.error is not None
    assert "could not run OpenCode CLI" in res.error
    assert secret not in json.dumps(res.to_dict())


@pytest.mark.asyncio
async def test_connect_provider_key_401_rolls_back_new_credential_and_redacts(
    tmp_path: Path,
) -> None:
    secret = "sk-rollback-secret-401"
    runner = FakeCliRunner(
        auth={"deepseek": ["cred_old"]},
        run_results=CliResult(
            returncode=1,
            stdout="",
            stderr=(
                "\x1b[31mError: Provider request failed with HTTP 401: "
                f"Unauthorized ({secret})\x1b[0m\n"
            ),
        ),
    )
    adapter, _ = _adapter(tmp_path, runner)

    res = await adapter.connect_provider_key("deepseek", secret, directory=tmp_path)
    assert res.ok is False
    assert res.ask_set_default is False
    assert res.added_models == ()
    assert res.recommended_default is None
    assert res.auth_confirmed is True
    assert runner.logouts == [("deepseek", "cred_new_deepseek")]
    assert runner.auth["deepseek"] == ["cred_old"]
    assert res.validation is not None
    assert res.validation["rolled_back"] is True
    assert res.validation["error"] == (
        "Error: Provider request failed with HTTP 401: Unauthorized ([REDACTED])"
    )
    assert res.error == (
        "API key validation failed for `deepseek/deepseek-chat`: "
        "Error: Provider request failed with HTTP 401: Unauthorized ([REDACTED])"
    )
    assert secret not in json.dumps(res.to_dict())


@pytest.mark.asyncio
async def test_connect_provider_key_timeout_with_retrying_line_fails_and_rolls_back(
    tmp_path: Path,
) -> None:
    secret = "sk-timeout-secret"
    runner = FakeCliRunner(
        auth={"deepseek": ["cred_old"]},
        run_results=CliResult(
            returncode=None,
            stdout="",
            stderr=(
                f"! retrying (attempt 4): Can't reach api.example.com ({secret})\n"
            ),
            timed_out=True,
        ),
    )
    adapter, _ = _adapter(tmp_path, runner, run_timeout_s=7.5)

    res = await adapter.connect_provider_key("deepseek", secret, directory=tmp_path)
    assert res.ok is False
    assert res.ask_set_default is False
    assert res.added_models == ()
    assert res.recommended_default is None
    assert res.auth_confirmed is True
    assert res.validation is not None
    assert res.validation["rolled_back"] is True
    assert res.validation["error"] is not None
    assert res.validation["error"].startswith("Test prompt timed out after 7.5s")
    assert "! retrying (attempt 4)" in res.validation["error"]
    assert secret not in json.dumps(res.to_dict())
    assert runner.logouts == [("deepseek", "cred_new_deepseek")]


# ---------------------------------------------------------------------------
# 3. configure_custom_provider
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_custom_provider_success_when_receipt_is_only_in_models(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "opencode.json"
    runner = FakeCliRunner(auth={}, models=["gw/custom-1"])
    adapter, _ = _adapter(tmp_path, runner, config_path=config_path)
    secret = "sk-custom-good-123"

    res = await adapter.configure_custom_provider(
        CustomProviderSpec(
            provider_id="gw",
            name="Gateway",
            base_url="https://api.example.com/v1",
            api_key=secret,
            model_ids=("custom-1",),
        ),
        directory=tmp_path,
    )
    assert res.ok is True
    assert res.ask_set_default is True
    assert res.auth_confirmed is True
    assert res.recommended_default == {"provider": "gw", "id": "custom-1"}
    assert res.validation is not None
    assert res.validation["ok"] is True
    assert res.validation["model"] == "custom-1"
    assert res.validation["rolled_back"] is False
    assert secret not in json.dumps(res.to_dict())
    assert config_path.exists()
    # Receipt via `opencode models` fallback ran.
    assert any(c["args"][1:2] == ["models"] for c in runner.calls)


@pytest.mark.asyncio
async def test_custom_provider_failed_prompt_restores_config_and_backup_stays(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "opencode.json"
    original = '// keep this comment\n{"model": "opencode/free"}\n'
    config_path.write_text(original, encoding="utf-8")
    secret = "sk-custom-secret-bad"
    runner = FakeCliRunner(
        auth={},
        models=["my-gw/custom-1"],
        run_results=CliResult(
            returncode=1,
            stdout="",
            stderr=f"Error: HTTP 401 Unauthorized {secret}\n",
        ),
    )
    adapter, client = _adapter(tmp_path, runner, config_path=config_path)

    res = await adapter.configure_custom_provider(
        CustomProviderSpec(
            provider_id="my-gw",
            name="My GW",
            base_url="https://api.example.com/v1",
            api_key=secret,
            model_ids=("custom-1",),
        ),
        directory=tmp_path,
    )
    assert res.ok is False
    assert res.ask_set_default is False
    assert res.added_models == ()
    assert res.recommended_default is None
    assert res.auth_confirmed is True
    assert res.validation is not None
    assert res.validation["rolled_back"] is True
    assert secret not in json.dumps(res.to_dict())
    assert config_path.read_text(encoding="utf-8") == original
    assert client.reloads >= 2
    backups = list(tmp_path.glob("opencode.json.backup-*"))
    assert len(backups) == 1


@pytest.mark.asyncio
async def test_custom_provider_failed_prompt_deletes_newly_created_config(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "new-parent" / "opencode.json"
    runner = FakeCliRunner(
        auth={},
        models=["absent-gw/custom-1"],
        run_results=CliResult(returncode=1, stdout="", stderr="Error: HTTP 401\n"),
    )
    adapter, _ = _adapter(tmp_path, runner, config_path=config_path)

    res = await adapter.configure_custom_provider(
        CustomProviderSpec(
            provider_id="absent-gw",
            name="Absent",
            base_url="https://api.example.com/v1",
            api_key="sk-absent-secret",
            model_ids=("custom-1",),
        ),
        directory=tmp_path,
    )
    assert res.ok is False
    assert res.ask_set_default is False
    assert res.added_models == ()
    assert res.recommended_default is None
    assert res.validation is not None
    assert res.validation["rolled_back"] is True
    assert not config_path.exists()


# ---------------------------------------------------------------------------
# 4. verify_cli_providers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verify_cli_with_baseline_rolls_back_only_new_credentials(
    tmp_path: Path,
) -> None:
    runner = FakeCliRunner(
        auth={"deepseek": ["cred_old", "cred_new"]},
        run_results=CliResult(
            returncode=1,
            stdout="",
            stderr="Error: Provider request failed with HTTP 401\n",
        ),
    )
    client = FakeClient(
        runner,
        models=[
            {"providerID": "deepseek", "modelID": "deepseek-chat", "name": "DeepSeek Chat"}
        ],
    )
    adapter, _ = _adapter(tmp_path, runner, client=client)

    res = await adapter.verify_cli_providers(
        provider_id="deepseek",
        directory=tmp_path,
        baseline_credential_ids=frozenset({"cred_old"}),
    )
    assert res.ok is False
    assert res.ask_set_default is False
    assert res.added_models == ()
    assert res.recommended_default is None
    assert res.auth_confirmed is True
    assert runner.logouts == [("deepseek", "cred_new")]
    assert runner.auth["deepseek"] == ["cred_old"]
    assert res.validation is not None
    assert res.validation["rolled_back"] is True
    assert res.validation["provider"] == "deepseek"
    assert res.validation["model"] == "deepseek-chat"
    assert res.error == (
        "API key validation failed for `deepseek/deepseek-chat`: "
        "Error: Provider request failed with HTTP 401"
    )
    assert "opencode auth logout" not in res.error


@pytest.mark.asyncio
async def test_verify_cli_without_baseline_reports_and_suggests_manual_logout(
    tmp_path: Path,
) -> None:
    runner = FakeCliRunner(
        auth={"deepseek": ["cred_old"]},
        run_results=CliResult(
            returncode=1,
            stdout="",
            stderr="Error: Provider request failed with HTTP 401\n",
        ),
    )
    client = FakeClient(
        runner,
        models=[
            {"providerID": "deepseek", "modelID": "deepseek-chat", "name": "DeepSeek Chat"}
        ],
    )
    adapter, _ = _adapter(tmp_path, runner, client=client)

    res = await adapter.verify_cli_providers(provider_id="deepseek", directory=tmp_path)
    assert res.ok is False
    assert res.ask_set_default is False
    assert res.added_models == ()
    assert res.recommended_default is None
    assert res.auth_confirmed is True
    assert runner.logouts == []
    assert res.validation is not None
    assert res.validation["rolled_back"] is False
    assert res.error is not None
    assert res.error.startswith(
        "API key validation failed for `deepseek/deepseek-chat`: "
    )
    assert "opencode auth logout deepseek" in res.error


# ---------------------------------------------------------------------------
# 5. Service model_id forwarding & validation notice
# ---------------------------------------------------------------------------


class _FakeHarness:
    name = "opencode"

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    async def list_providers(self, *, directory: Path | None = None) -> list[Any]:
        return []

    async def connect_provider_key(
        self,
        provider_id: str,
        api_key: str,
        *,
        label: str | None = None,
        directory: Path | None = None,
        model_id: str | None = None,
    ) -> ProviderConnectResult:
        self.calls.append(("connect", provider_id, model_id, label))
        return ProviderConnectResult(
            ok=True,
            provider_id=provider_id,
            added_models=({"provider": provider_id, "id": "m1", "name": "m1"},),
            recommended_default={"provider": provider_id, "id": "m1"},
            ask_set_default=True,
            auth_confirmed=True,
            validation={
                "ok": True,
                "provider": provider_id,
                "model": model_id or "m1",
                "reply": "OK",
                "exact_match": True,
                "error": None,
                "elapsed_s": 0.1,
                "rolled_back": False,
            },
            message="Connected",
        )

    async def verify_cli_providers(
        self,
        *,
        provider_id: str | None = None,
        directory: Path | None = None,
        model_id: str | None = None,
        baseline_credential_ids: frozenset[str] | None = None,
    ) -> ProviderConnectResult:
        self.calls.append(
            ("verify", provider_id, model_id, baseline_credential_ids)
        )
        return ProviderConnectResult(
            ok=True,
            provider_id=provider_id or "deepseek",
            added_models=({"provider": "deepseek", "id": "m1", "name": "m1"},),
            recommended_default={"provider": "deepseek", "id": "m1"},
            ask_set_default=True,
            auth_confirmed=True,
            validation={
                "ok": True,
                "provider": "deepseek",
                "model": model_id or "m1",
                "reply": "OK",
                "exact_match": True,
                "error": None,
                "elapsed_s": 0.1,
                "rolled_back": False,
            },
            message="Verified",
        )


@pytest.mark.asyncio
async def test_service_forwards_model_id_baseline_and_sets_validation_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MY_SERVICE_KEY", "sk-service-secret")
    cfg = ServerConfig.from_env(tmp_path)
    harness = _FakeHarness()
    service = DelegationService(
        cfg,
        DaemonPool(cfg),
        FakeClient(FakeCliRunner()),  # type: ignore[arg-type]
        harness=harness,  # type: ignore[arg-type]
    )

    imported = await service.manage_provider(
        "import_env",
        provider_id="deepseek",
        env_var="MY_SERVICE_KEY",
        directory=str(tmp_path),
        model_id="m1",
    )
    assert imported.ok is True
    assert imported.auth_confirmed is True
    assert imported.validation is not None
    assert imported.validation_notice == VALIDATION_NOTICE
    assert harness.calls[-1] == ("connect", "deepseek", "m1", None)
    assert "sk-service-secret" not in json.dumps(imported.model_dump())

    verified = await service.manage_provider(
        "verify_cli",
        provider_id="deepseek",
        directory=str(tmp_path),
        model_id="m2",
        baseline_credential_ids=frozenset({"cred_old"}),
    )
    assert verified.ok is True
    assert verified.validation_notice == VALIDATION_NOTICE
    assert verified.auth_confirmed is True
    assert harness.calls[-1] == (
        "verify",
        "deepseek",
        "m2",
        frozenset({"cred_old"}),
    )

    missing = await service.manage_provider(
        "import_env",
        provider_id="deepseek",
        env_var="MISSING_SERVICE_KEY",
        directory=str(tmp_path),
    )
    assert missing.ok is False
    assert missing.validation_notice == VALIDATION_NOTICE
    assert missing.ask_set_default is False


# ---------------------------------------------------------------------------
# 6. Portal page & CLI notice/failure behavior
# ---------------------------------------------------------------------------


def test_portal_page_mentions_test_prompt_and_keeps_form_open_for_retry() -> None:
    html = portal_mod._render_portal_html(token="tok", providers=())
    assert "Reply with exactly: OK" in html
    assert "opencode auth list" in html
    assert "opencode run" in html
    assert "Connect, Test &amp; Verify" in html
    assert "Connecting and sending test prompt…" in html
    assert 'id="api-form"' in html
    assert "showStatus(false, data.error" in html
    assert "btn.disabled = false" in html


def _patch_cli_runtime(
    monkeypatch: pytest.MonkeyPatch,
    fake_service_cls: type[Any],
) -> None:
    import agy_opencode_mcp.daemon.http_client as http_client_mod
    import agy_opencode_mcp.daemon.manager as manager_mod
    import agy_opencode_mcp.tools.delegation.service as service_mod

    class FakePool:
        def __init__(self, cfg: Any) -> None:
            self.cfg = cfg

        async def stop_all(self) -> None:
            return None

    class FakeClient:
        def __init__(self, pool: Any) -> None:
            self.pool = pool

        async def close(self) -> None:
            return None

    monkeypatch.setattr(service_mod, "DelegationService", fake_service_cls)
    monkeypatch.setattr(http_client_mod, "OpenCodeClient", FakeClient)
    monkeypatch.setattr(manager_mod, "DaemonPool", FakePool)


def test_cli_api_add_prints_validation_notice_and_fails_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: dict[str, Any] = {}

    class FakeService:
        def __init__(self, cfg: Any, pool: Any, client: Any) -> None:
            pass

        async def manage_provider(self, action: str, **kwargs: Any) -> ProviderManageResult:
            captured["action"] = action
            captured["kwargs"] = kwargs
            return ProviderManageResult(
                action="import_env",
                ok=False,
                provider_id="deepseek",
                error=(
                    "API key validation failed for `deepseek/deepseek-chat`: "
                    "HTTP 401 Unauthorized"
                ),
            )

    monkeypatch.setenv("DELEGATION_SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setenv("MY_CLI_KEY", "sk-cli-secret-777")
    _patch_cli_runtime(monkeypatch, FakeService)

    rc = cli.main(
        [
            "api",
            "add",
            "--provider",
            "deepseek",
            "--from-env",
            "MY_CLI_KEY",
            "--model",
            "deepseek-chat",
        ]
    )
    out = capsys.readouterr()
    assert rc == 1
    assert VALIDATION_NOTICE in out.out
    assert "API key validation failed for `deepseek/deepseek-chat`" in out.err
    assert captured["action"] == "import_env"
    assert captured["kwargs"]["model_id"] == "deepseek-chat"
    assert "sk-cli-secret-777" not in out.out
    assert "sk-cli-secret-777" not in out.err


def test_cli_api_add_mode_cli_snapshots_baseline_before_login(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import agy_opencode_mcp.daemon.manager as manager_mod

    captured: dict[str, Any] = {}
    subprocess_calls: list[tuple[list[str], bool]] = []

    class FakeProbe:
        def auth_list(self) -> list[AuthEntry]:
            return [
                AuthEntry(
                    id="deepseek",
                    name="DeepSeek",
                    credential_ids=("cred_old",),
                )
            ]

    class FakeService:
        def __init__(self, cfg: Any, pool: Any, client: Any) -> None:
            pass

        async def manage_provider(self, action: str, **kwargs: Any) -> ProviderManageResult:
            captured["action"] = action
            captured["kwargs"] = kwargs
            return ProviderManageResult(
                action="verify_cli",
                ok=True,
                provider_id="deepseek",
                auth_confirmed=True,
                validation={"ok": True, "rolled_back": False},
                message="Verified",
            )

    monkeypatch.setenv("DELEGATION_SETTINGS_FILE", str(tmp_path / "settings.json"))
    _patch_cli_runtime(monkeypatch, FakeService)
    monkeypatch.setattr(manager_mod, "resolve_opencode_binary", lambda binary: "opencode.exe")
    monkeypatch.setattr(cli, "_build_cli_probe", lambda cfg: FakeProbe())
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda argv, check=False: subprocess_calls.append((list(argv), bool(check))),
    )

    rc = cli.main(["api", "add", "--mode", "cli", "--provider", "deepseek"])
    out = capsys.readouterr()
    assert rc == 0
    assert VALIDATION_NOTICE in out.out
    assert subprocess_calls == [(["opencode.exe", "auth", "login"], False)]
    assert captured["action"] == "verify_cli"
    assert captured["kwargs"]["baseline_credential_ids"] == frozenset({"cred_old"})


def test_portal_rejected_submission_is_remembered_and_reported_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed validation keeps the portal open; if it then times out, the last error is surfaced."""
    import asyncio
    import threading
    import urllib.error
    import urllib.parse
    import urllib.request

    secret = "sk-portal-bad-key"
    rejected = ProviderConnectResult(
        ok=False,
        provider_id="deepseek",
        auth_confirmed=True,
        validation={"ok": False, "error": "Error: HTTP 401", "rolled_back": True},
        error="API key validation failed for `deepseek/deepseek-chat`: Error: HTTP 401",
    )

    class _RejectingHarness(_FakeHarness):
        async def connect_provider_key(self, provider_id: str, api_key: str, **kwargs: Any) -> ProviderConnectResult:  # type: ignore[override]
            return rejected

    created: list[Any] = []
    real_portal_cls = portal_mod.DirectApiPortalServer

    class _RecordingPortal(real_portal_cls):  # type: ignore[misc,valid-type]
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            created.append(self)

    import agy_opencode_mcp.tools.delegation.service as service_mod

    monkeypatch.setattr(service_mod, "DirectApiPortalServer", _RecordingPortal)

    cfg = ServerConfig.from_env(tmp_path)
    service = DelegationService(
        cfg,
        DaemonPool(cfg),
        FakeClient(FakeCliRunner()),  # type: ignore[arg-type]
        harness=_RejectingHarness(),  # type: ignore[arg-type]
    )

    def _submit_when_ready() -> None:
        for _ in range(200):
            if created and created[0]._httpd is not None:
                break
            threading.Event().wait(0.01)
        portal = created[0]
        url = f"http://127.0.0.1:{portal.port}/api/submit?token={urllib.parse.quote(portal.token, safe='')}"
        body = json.dumps({"mode": "builtin", "provider_id": "deepseek", "api_key": secret}).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=10)
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            payload = json.loads(exc.read().decode("utf-8"))
            assert payload["ok"] is False
            assert secret not in json.dumps(payload)

    submitter = threading.Thread(target=_submit_when_ready, daemon=True)
    submitter.start()
    res = asyncio.run(
        service.manage_provider("open_portal", wait_timeout_s=1.5, open_browser=False, directory=str(tmp_path))
    )
    submitter.join(timeout=5)

    assert res.ok is False
    assert res.timed_out is True
    assert res.ask_set_default is False
    assert res.error == rejected.error
    assert res.auth_confirmed is True
    assert res.validation is not None and res.validation["rolled_back"] is True
    assert res.validation_notice == VALIDATION_NOTICE
    assert secret not in json.dumps(res.model_dump())
