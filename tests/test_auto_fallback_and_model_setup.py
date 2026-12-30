"""Tests for automatic rate-limit fallback cascade, min-1 fallback invariant, and model setup wizard."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from agy_opencode_mcp import cli
from agy_opencode_mcp.config import ServerConfig
from agy_opencode_mcp.contract.models import ModelSpec, TargetFiles, VerificationSpec
from agy_opencode_mcp.daemon.credentials import EphemeralCredentials
from agy_opencode_mcp.daemon.http_client import OpenCodeClient
from agy_opencode_mcp.daemon.manager import DaemonInfo, DaemonManager
from agy_opencode_mcp.model_setup import (
    ModelSetupResult,
    TkModelConfigWindow,
    filter_model_choices,
    parse_opencode_models_output,
    run_cli_model_wizard,
    validate_model_selection,
)
from agy_opencode_mcp.settings import (
    DEFAULT_FALLBACK_MODELS,
    DEFAULT_MODEL_REF,
    FallbackModelOption,
    ModelRef,
    load_settings,
    update_model_settings,
)
from agy_opencode_mcp.tools.delegation.results import estimate_rate_limit_expiry
from agy_opencode_mcp.tools.delegation.service import DelegationService


def _init_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "test_app.py").write_text(
        "from app import VALUE\nassert VALUE == 2\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


class _PerModelFakeBackend:
    """Fake OpenCode backend that lets each `<provider>/<id>` fail (429 / SSE error) or succeed."""

    def __init__(
        self,
        repo: Path,
        *,
        fail_http_429: set[str] | None = None,
        retry_after_by_model: dict[str, str] | None = None,
        fail_sse_sessions: set[int] | None = None,
        mutate_on_success: bool = True,
    ) -> None:
        self.repo = repo
        self.fail_http_429 = {m.lower() for m in (fail_http_429 or set())}
        self.retry_after_by_model = {
            k.lower(): v for k, v in (retry_after_by_model or {}).items()
        }
        self.fail_sse_sessions = set(fail_sse_sessions or set())
        self.mutate_on_success = mutate_on_success
        self.prompted_models: list[str] = []
        self._session_counter = 0
        self._last_model_for_session: dict[str, str] = {}

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/api/model":
            return httpx.Response(200, json={"providers": []})
        if request.method == "POST" and path == "/api/session":
            self._session_counter += 1
            return httpx.Response(200, json={"id": f"ses_auto_{self._session_counter:04d}"})
        if request.method == "POST" and path.endswith("/model"):
            return httpx.Response(200, json={"ok": True})
        if request.method == "POST" and path.endswith("/prompt"):
            sid = path.split("/")[3]
            body = json.loads(request.content.decode("utf-8"))
            model_obj = body.get("model") or {}
            qualified = f"{model_obj.get('providerID', '')}/{model_obj.get('modelID', '')}"
            self.prompted_models.append(qualified)
            self._last_model_for_session[sid] = qualified
            if qualified.lower() in self.fail_http_429:
                headers: dict[str, str] = {}
                if qualified.lower() in self.retry_after_by_model:
                    headers["Retry-After"] = self.retry_after_by_model[qualified.lower()]
                return httpx.Response(
                    429,
                    headers=headers,
                    json={"error": f"Rate limit exceeded for {qualified}"},
                )
            if self._session_counter not in self.fail_sse_sessions and self.mutate_on_success:
                (self.repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            return httpx.Response(200, json={"status": "accepted"})
        if request.method == "GET" and path == "/api/event":
            sid = f"ses_auto_{self._session_counter:04d}"
            if self._session_counter in self.fail_sse_sessions:
                payload = (
                    'data: {"type":"server.connected","data":{}}\n\n'
                    f"data: {json.dumps({'type': 'session.error', 'data': {'sessionID': sid, 'error': 'Out of tokens on opencode/primary-free'}})}\n\n"
                )
            else:
                payload = (
                    'data: {"type":"server.connected","data":{}}\n\n'
                    f"data: {json.dumps({'type': 'session.idle', 'data': {'sessionID': sid}})}\n\n"
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=payload.encode("utf-8"),
            )
        if request.method == "GET" and path.endswith("/message"):
            sid = path.split("/")[3]
            qualified = self._last_model_for_session.get(sid, "")
            return httpx.Response(
                200,
                json={
                    "messages": [
                        {
                            "id": "msg_a1",
                            "type": "assistant",
                            "time": {"created": 1001},
                            "cost": 0.0,
                            "tokens": {"input": 100, "output": 20},
                            "parts": [{"type": "text", "text": f"Completed with {qualified}"}],
                        },
                        {"id": "msg_i1", "type": "idle", "time": {"created": 1002}},
                    ]
                },
            )
        if request.method == "GET" and path.startswith("/api/session/"):
            sid = path.split("/")[3]
            return httpx.Response(200, json={"id": sid, "status": "idle"})
        return httpx.Response(404, json={"error": f"Unhandled {request.method} {path}"})


def _make_service(
    repo: Path,
    settings_file: Path,
    backend: _PerModelFakeBackend,
) -> DelegationService:
    cfg = replace(
        ServerConfig.from_env(repo),
        auto_serve=True,
        settings_file=settings_file,
    )
    creds = EphemeralCredentials()
    creds.set_password("pw_demo")
    dm = DaemonManager(cfg, creds)
    dm._port = 4096

    async def fake_ensure_running(
        directory: Path | None = None, *, verify_health: bool = True
    ) -> DaemonInfo:
        return DaemonInfo("ready", 111, 4096, "127.0.0.1", str(repo), 1.0, 0, "2.5.0")

    dm.ensure_running = fake_ensure_running  # type: ignore[method-assign]
    client = OpenCodeClient(
        dm,
        transport=httpx.MockTransport(backend.handle),
    )
    return DelegationService(cfg, dm, client)


# ---------------------------------------------------------------------------
# 1. Settings 0..3 optional fallbacks & expiry estimation
# ---------------------------------------------------------------------------


def test_settings_allows_zero_fallbacks_and_excludes_default(tmp_path: Path) -> None:
    settings_file = tmp_path / "settings.json"
    updated = update_model_settings(
        settings_file,
        default_model="opencode/deepseek-v4.1-flash-free",
        fallback_models=[],
    )
    assert updated.fallback_models == ()
    assert load_settings(settings_file).fallback_models == ()

    # Passing only default_model in fallback_models cleanly deduplicates it out -> 0 fallbacks
    deduped = update_model_settings(
        settings_file,
        default_model="opencode/deepseek-v4.1-flash-free",
        fallback_models=["opencode/deepseek-v4.1-flash-free"],
    )
    assert deduped.fallback_models == ()


def test_rate_limit_expiry_estimation_from_headers_body_text_and_defaults() -> None:
    now = datetime(2026, 12, 30, 15, 0, 0, tzinfo=timezone.utc)

    est_header = estimate_rate_limit_expiry(
        "HTTP 429 rate limit",
        headers={"Retry-After": "900"},
        now=now,
    )
    assert est_header.source == "provider"
    assert est_header.retry_after_s == 900
    assert est_header.human_duration == "15m"
    assert est_header.retry_at_iso == "2026-12-30T15:15:00Z"

    est_reset = estimate_rate_limit_expiry(
        "HTTP 429",
        headers={"x-ratelimit-reset-requests": "2m30s"},
        now=now,
    )
    assert est_reset.source == "provider"
    assert est_reset.retry_after_s == 150
    assert est_reset.human_duration == "2m 30s"

    est_phrase = estimate_rate_limit_expiry(
        "Rate limit reached. Please try again in 20 minutes.",
        now=now,
    )
    assert est_phrase.source == "provider"
    assert est_phrase.retry_after_s == 1200
    assert est_phrase.human_duration == "20m"

    est_default_burst = estimate_rate_limit_expiry("HTTP 429 Too Many Requests", now=now)
    assert est_default_burst.source == "estimated"
    assert est_default_burst.human_duration == "5m"

    est_default_quota = estimate_rate_limit_expiry("Out of tokens / quota exceeded", now=now)
    assert est_default_quota.source == "estimated"
    assert est_default_quota.human_duration == "1h"


# ---------------------------------------------------------------------------
# 2. Automatic fallback cascade (no asking, default_model stays unchanged)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_fallback_cascades_on_429_and_keeps_active_default_unchanged(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    settings_file = tmp_path / "settings.json"
    update_model_settings(
        settings_file,
        default_model="opencode/primary-free",
        fallback_models=[
            "opencode/alt-one",
            "opencode/alt-two",
            "opencode/alt-three",
        ],
    )
    backend = _PerModelFakeBackend(
        tmp_path,
        fail_http_429={"opencode/primary-free", "opencode/alt-one"},
        mutate_on_success=True,
    )
    svc = _make_service(tmp_path, settings_file, backend)

    progress_notes: list[str] = []

    async def capture_progress(_step: float, msg: str) -> None:
        progress_notes.append(msg)

    res, is_err = await svc.delegate_build(
        objective="Update VALUE to 2.",
        target_files=TargetFiles(modify=["app.py"]),
        verification=VerificationSpec(command="python test_app.py"),
        directory=str(tmp_path),
        on_progress=capture_progress,
    )
    await svc.client.close()

    assert not is_err
    assert res.status == "completed"
    assert backend.prompted_models == [
        "opencode/primary-free",
        "opencode/alt-one",
        "opencode/alt-two",
    ]
    assert "[Auto-fallback]" in res.summary
    assert "opencode/alt-two" in res.summary
    assert any("opencode/alt-one" in note for note in progress_notes)
    assert any("opencode/alt-two" in note for note in progress_notes)
    # Persisted active default MUST remain untouched!
    reloaded = load_settings(settings_file)
    assert reloaded.default_model == ModelRef(provider="opencode", id="primary-free")


@pytest.mark.asyncio
async def test_auto_fallback_cascades_on_sse_out_of_tokens_for_discover(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    settings_file = tmp_path / "settings.json"
    update_model_settings(
        settings_file,
        default_model="opencode/primary-free",
        fallback_models=["opencode/alt-one"],
    )
    backend = _PerModelFakeBackend(
        tmp_path,
        fail_sse_sessions={1},
        mutate_on_success=False,
    )
    svc = _make_service(tmp_path, settings_file, backend)

    res, is_err = await svc.delegate_discover(
        objective="Inspect app.py.",
        read_only=["app.py"],
        directory=str(tmp_path),
    )
    await svc.client.close()

    assert not is_err
    assert res.status == "completed"
    assert backend.prompted_models == ["opencode/primary-free", "opencode/alt-one"]
    assert "[Auto-fallback]" in res.summary
    assert load_settings(settings_file).default_model == ModelRef(
        provider="opencode", id="primary-free"
    )


@pytest.mark.asyncio
async def test_zero_fallbacks_hands_over_to_agy_with_retry_window(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    settings_file = tmp_path / "settings.json"
    update_model_settings(
        settings_file,
        default_model="opencode/primary-free",
        fallback_models=[],
    )
    backend = _PerModelFakeBackend(
        tmp_path,
        fail_http_429={"opencode/primary-free"},
        retry_after_by_model={"opencode/primary-free": "900"},
        mutate_on_success=False,
    )
    svc = _make_service(tmp_path, settings_file, backend)

    res, is_err = await svc.delegate_discover(
        objective="Inspect app.py with 0 fallbacks configured.",
        read_only=["app.py"],
        directory=str(tmp_path),
    )
    await svc.client.close()

    assert is_err
    assert res.status == "failed"
    assert backend.prompted_models == ["opencode/primary-free"]
    assert "hand over to Antigravity (AGY)" in res.summary
    assert "no fallback alternatives are configured" in res.summary
    assert "~15m" in res.summary
    assert "do NOT delegate again until this window expires" in res.summary
    assert load_settings(settings_file).default_model == ModelRef(
        provider="opencode", id="primary-free"
    )


@pytest.mark.asyncio
async def test_auto_fallback_exhausted_tries_all_3_and_reports_earliest_expiry(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    settings_file = tmp_path / "settings.json"
    update_model_settings(
        settings_file,
        default_model="opencode/primary-free",
        fallback_models=["opencode/alt-one", "opencode/alt-two", "opencode/alt-three"],
    )
    backend = _PerModelFakeBackend(
        tmp_path,
        fail_http_429={
            "opencode/primary-free",
            "opencode/alt-one",
            "opencode/alt-two",
            "opencode/alt-three",
        },
        retry_after_by_model={
            "opencode/primary-free": "3600",
            "opencode/alt-one": "900",
            "opencode/alt-two": "600",  # earliest (10m)
            "opencode/alt-three": "1800",
        },
        mutate_on_success=False,
    )
    svc = _make_service(tmp_path, settings_file, backend)

    res, is_err = await svc.delegate_discover(
        objective="Inspect app.py when all models fail.",
        read_only=["app.py"],
        directory=str(tmp_path),
    )
    await svc.client.close()

    assert is_err
    assert res.status == "failed"
    assert backend.prompted_models == [
        "opencode/primary-free",
        "opencode/alt-one",
        "opencode/alt-two",
        "opencode/alt-three",
    ]
    assert "hand over to Antigravity (AGY)" in res.summary
    assert "opencode/primary-free" in res.summary
    assert "opencode/alt-one" in res.summary
    assert "opencode/alt-two" in res.summary
    assert "opencode/alt-three" in res.summary
    assert "~10m" in res.summary
    assert "do NOT delegate again until this window expires" in res.summary
    assert load_settings(settings_file).default_model == ModelRef(
        provider="opencode", id="primary-free"
    )


@pytest.mark.asyncio
async def test_explicit_non_default_model_override_does_not_silently_cascade(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    settings_file = tmp_path / "settings.json"
    update_model_settings(
        settings_file,
        default_model="opencode/primary-free",
        fallback_models=["opencode/alt-one"],
    )
    backend = _PerModelFakeBackend(
        tmp_path,
        fail_http_429={"anthropic/claude-opus"},
        mutate_on_success=False,
    )
    svc = _make_service(tmp_path, settings_file, backend)

    res, is_err = await svc.delegate_discover(
        objective="Inspect app.py with explicit non-default model.",
        read_only=["app.py"],
        model=ModelSpec(provider="anthropic", id="claude-opus"),
        directory=str(tmp_path),
    )
    await svc.client.close()

    assert is_err
    assert res.status == "failed"
    assert backend.prompted_models == ["anthropic/claude-opus"]


# ---------------------------------------------------------------------------
# 3. Smooth model setup wizard (CLI, Tk, installer, patcher)
# ---------------------------------------------------------------------------


def test_parse_filter_and_validate_model_selection() -> None:
    raw_output = (
        "\x1b[32mdeepseek/deepseek-flash\x1b[0m\n"
        "opencode/deepseek-v4.1-flash-free\n"
        "Not a model line\n"
        "anthropic/claude-sonnet-4\n"
        "DEEPSEEK/deepseek-flash\n"
    )
    parsed = parse_opencode_models_output(raw_output)
    assert parsed == [
        "anthropic/claude-sonnet-4",
        "deepseek/deepseek-flash",
        "opencode/deepseek-v4.1-flash-free",
    ]
    assert filter_model_choices(parsed, "deepseek") == [
        "deepseek/deepseek-flash",
        "opencode/deepseek-v4.1-flash-free",
    ]

    default_ref, fallbacks = validate_model_selection(
        "opencode/deepseek-v4.1-flash-free",
        ["deepseek/deepseek-flash", "", "anthropic/claude-sonnet-4"],
    )
    assert default_ref.qualified == "opencode/deepseek-v4.1-flash-free"
    assert [m.qualified for m in fallbacks] == [
        "deepseek/deepseek-flash",
        "anthropic/claude-sonnet-4",
    ]

    # 0 fallbacks is valid (optional)
    d_zero, fbs_zero = validate_model_selection("opencode/deepseek-v4.1-flash-free", ["", ""])
    assert d_zero.qualified == "opencode/deepseek-v4.1-flash-free"
    assert fbs_zero == ()

    with pytest.raises(ValueError, match="different from the default model"):
        validate_model_selection(
            "opencode/deepseek-v4.1-flash-free",
            ["opencode/deepseek-v4.1-flash-free"],
        )


def test_cli_model_wizard_search_pick_validation_and_persistence(tmp_path: Path) -> None:
    settings_file = tmp_path / "settings.json"
    current = load_settings(settings_file)
    available = [
        "anthropic/claude-sonnet-4",
        "deepseek/deepseek-flash",
        "openai/gpt-4.1",
        "opencode/deepseek-v4.1-flash-free",
        "opencode/muse-ember-1.1-free",
    ]
    answers = iter(
        [
            "",  # keep default opencode/deepseek-v4.1-flash-free
            "opencode/deepseek-v4.1-flash-free",  # invalid duplicate of default -> re-prompted
            "/openai",  # search filter -> 1. openai/gpt-4.1
            "1",  # select openai/gpt-4.1 for Fallback 1
            "anthropic/claude-sonnet-4",  # Fallback 2
            "-",  # clear optional Fallback 3
        ]
    )
    logs: list[str] = []
    result = run_cli_model_wizard(
        current=current,
        available_models=available,
        settings_file=settings_file,
        input_fn=lambda _prompt: next(answers),
        output_fn=logs.append,
    )
    assert result.saved is True
    assert result.default_model == DEFAULT_MODEL_REF
    assert [m.qualified for m in result.fallback_models] == [
        "openai/gpt-4.1",
        "anthropic/claude-sonnet-4",
    ]
    assert any("already selected" in line for line in logs)
    reloaded = load_settings(settings_file)
    assert [m.qualified for m in reloaded.fallback_models] == [
        "openai/gpt-4.1",
        "anthropic/claude-sonnet-4",
    ]


def test_tk_model_config_window_layout_filter_and_optional_fallbacks(tmp_path: Path) -> None:
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    saved_payload: list[tuple[ModelRef, tuple[FallbackModelOption, ...]]] = []
    try:
        root.withdraw()
        current = load_settings(tmp_path / "settings.json")
        available = [
            "anthropic/claude-sonnet-4",
            "openai/gpt-4.1",
            "opencode/deepseek-v4.1-flash-free",
            "opencode/deepseek-flash",
        ]
        widgets = TkModelConfigWindow()._build_dialog(
            root,
            current=current,
            available_models=available,
            on_save=lambda d, fbs: saved_payload.append((d, fbs)),
            on_cancel=lambda: None,
        )
        root.update_idletasks()

        # Live filter narrows dropdown options
        widgets.filter_var.set("claude")
        widgets.apply_filter()
        assert list(widgets.default_combo["values"]) == ["anthropic/claude-sonnet-4"]

        # Duplicate of default shows inline error and blocks save
        widgets.default_var.set("opencode/deepseek-v4.1-flash-free")
        widgets.fallback_vars[0].set("opencode/deepseek-v4.1-flash-free")
        widgets.fallback_vars[1].set("")
        widgets.fallback_vars[2].set("")
        widgets.trigger_save()
        assert not saved_payload
        assert "different from the default model" in str(widgets.error_label.cget("text"))

        # Empty fallbacks (0 alternatives) save cleanly
        for var in widgets.fallback_vars:
            var.set("")
        widgets.trigger_save()
        assert len(saved_payload) == 1
        assert saved_payload[0][0].qualified == "opencode/deepseek-v4.1-flash-free"
        assert saved_payload[0][1] == ()

        # Reset Defaults restores built-in values
        widgets.trigger_reset()
        assert widgets.default_var.get() == DEFAULT_MODEL_REF.qualified
        assert [var.get() for var in widgets.fallback_vars] == [
            DEFAULT_FALLBACK_MODELS[idx].qualified if idx < len(DEFAULT_FALLBACK_MODELS) else ""
            for idx in range(len(widgets.fallback_vars))
        ]
    finally:
        root.destroy()


def test_setup_configure_models_and_cli_config_setup_and_patcher_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import setup  # type: ignore[import-not-found]

    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("DELEGATION_SETTINGS_FILE", str(settings_file))

    assert "Skipped model setup" in setup.configure_models(settings_file, skip=True)
    assert "Would configure" in setup.configure_models(settings_file, dry_run=True)
    assert "Kept default/configured" in setup.configure_models(settings_file, yes=True)

    # Interactive setup wizard invocation through setup.configure_models
    answers = iter(["opencode/primary", "opencode/fallback-a", "-", "-"])
    msg = setup.configure_models(
        settings_file,
        ui="cli",
        input_fn=lambda _p: next(answers),
        output_fn=lambda _s: None,
    )
    assert "opencode/primary" in msg
    assert "opencode/fallback-a" in msg
    assert load_settings(settings_file).default_model == ModelRef(
        provider="opencode", id="primary"
    )

    # CLI `agy-opencode config set-fallbacks --clear` clears all fallbacks cleanly
    rc_clear = cli.main(["config", "set-fallbacks", "--clear", "--json"])
    assert rc_clear == 0
    clear_payload = json.loads(capsys.readouterr().out)
    assert clear_payload["fallback_models"] == []
    assert load_settings(settings_file).fallback_models == ()

    # CLI `agy-opencode config setup` delegates cleanly to run_model_setup_wizard
    import agy_opencode_mcp.model_setup as model_setup_mod

    called_ui: list[str] = []

    def fake_wizard(sf: Path | None = None, *, ui: str = "auto", **kwargs: Any) -> ModelSetupResult:
        called_ui.append(ui)
        cur = load_settings(sf)
        return ModelSetupResult(
            saved=True,
            skipped=False,
            default_model=cur.default_model,
            fallback_models=cur.fallback_models,
            settings_file=str(sf),
            ui=ui,
            message="Wizard completed.",
        )

    monkeypatch.setattr(model_setup_mod, "run_model_setup_wizard", fake_wizard)
    rc_setup = cli.main(["config", "setup", "--ui", "cli", "--json"])
    assert rc_setup == 0
    setup_payload = json.loads(capsys.readouterr().out)
    assert setup_payload["action"] == "setup"
    assert called_ui == ["cli"]

    # Patcher `agy-opencode update --configure-models` runs wizard after update
    from agy_opencode_mcp.patcher.interfaces import ApprovalDecision, PatchRunResult, UpdatePlan

    class _FakePatcher:
        def run(self, *_args: Any, **_kwargs: Any) -> PatchRunResult:
            return PatchRunResult(
                plan=UpdatePlan(checked_at="2026-12-30T00:00:00+00:00", components=()),
                decision=ApprovalDecision(
                    approved=True, selected_components=(), reason="up to date", source="auto"
                ),
                results=(),
                overall_status="up_to_date",
            )

    monkeypatch.setattr(cli, "_build_patcher", lambda _cfg: _FakePatcher())
    rc_upd = cli.main(["update", "--yes", "--ui", "cli", "--configure-models", "--json"])
    assert rc_upd == 0
    upd_payload = json.loads(capsys.readouterr().out)
    assert upd_payload["model_setup"]["saved"] is True
    assert called_ui == ["cli", "cli"]
