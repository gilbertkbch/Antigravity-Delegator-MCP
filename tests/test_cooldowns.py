from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from agy_opencode_mcp.cooldowns import (
    MAX_ESTIMATED_QUOTA_COOLDOWN_S,
    MAX_ESTIMATED_RATE_LIMIT_COOLDOWN_S,
    MAX_PROVIDER_COOLDOWN_S,
    clear_all_cooldowns,
    clear_model_cooldown,
    compute_model_availability,
    cooldowns_file_for_settings,
    get_model_cooldown,
    load_active_cooldowns,
    record_model_cooldown,
)
from agy_opencode_mcp.settings import reset_model_settings, update_model_settings
from agy_opencode_mcp.tools.delegation.results import is_cooldown_worthy_error


def test_cooldowns_file_derivation(tmp_path: Path) -> None:
    default = tmp_path / "antigravity-delegation-mcp-settings.json"
    assert cooldowns_file_for_settings(default).name == "antigravity-delegation-mcp-cooldowns.json"

    custom = tmp_path / "tenant-settings.json"
    assert cooldowns_file_for_settings(custom).name == "tenant-settings-cooldowns.json"


def test_record_load_clear_and_utc_iso(tmp_path: Path) -> None:
    settings = tmp_path / "custom.json"
    now = datetime.now(timezone.utc).timestamp()
    entry = record_model_cooldown(
        "OpenCode/DeepSeek-Free",
        now + 120,
        settings_file=settings,
        source="provider",
    )

    assert entry.model == "opencode/deepseek-free"
    assert entry.retry_at_epoch == now + 120
    assert entry.retry_at.endswith("Z")
    assert len(entry.retry_at) == 20

    loaded = get_model_cooldown("opencode/deepseek-free", settings)
    assert loaded is not None
    assert loaded.retry_at_epoch == entry.retry_at_epoch

    availability = compute_model_availability("OPENCODE/DEEPSEEK-FREE", settings)
    assert not availability.available
    assert availability.retry_at_epoch == entry.retry_at_epoch

    assert clear_model_cooldown("opencode/deepseek-free", settings)
    assert get_model_cooldown("opencode/deepseek-free", settings) is None


def test_expired_entries_are_pruned_and_overlong_future_is_clamped(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    path = cooldowns_file_for_settings(settings)
    now = datetime.now(timezone.utc).timestamp()
    path.write_text(json.dumps({
        "opencode/expired": {
            "model": "opencode/expired",
            "retry_at_epoch": now - 1,
            "retry_at": "2000-01-01T00:00:00Z",
        },
        "opencode/overlong": {
            "model": "opencode/overlong",
            "retry_at_epoch": now + MAX_PROVIDER_COOLDOWN_S + 500,
            "retry_at": "2099-01-01T00:00:00Z",
            "is_quota": True,
            "source": "provider",
        },
    }), encoding="utf-8")

    entries = load_active_cooldowns(settings)
    assert "opencode/expired" not in entries
    assert "opencode/overlong" in entries
    assert entries["opencode/overlong"].retry_at_epoch <= datetime.now(timezone.utc).timestamp() + MAX_PROVIDER_COOLDOWN_S


def test_record_caps_and_past_retry_uses_ttl(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    now = datetime.now(timezone.utc).timestamp()

    provider = record_model_cooldown("opencode/long", now + 999999, settings_file=settings)
    assert provider.retry_at_epoch <= datetime.now(timezone.utc).timestamp() + MAX_PROVIDER_COOLDOWN_S

    rate = record_model_cooldown("opencode/rate", now - 10, settings_file=settings, is_quota=False)
    assert rate.retry_at_epoch - datetime.now(timezone.utc).timestamp() <= MAX_ESTIMATED_RATE_LIMIT_COOLDOWN_S

    quota = record_model_cooldown("opencode/quota", now - 10, settings_file=settings, is_quota=True)
    assert quota.retry_at_epoch - datetime.now(timezone.utc).timestamp() <= MAX_ESTIMATED_QUOTA_COOLDOWN_S


def test_clear_all_cooldowns(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    now = datetime.now(timezone.utc).timestamp()
    record_model_cooldown("opencode/a", now + 60, settings_file=settings)
    record_model_cooldown("opencode/b", now + 60, settings_file=settings)
    assert clear_all_cooldowns(settings)
    assert load_active_cooldowns(settings) == {}


def test_update_and_reset_clear_selected_cooldowns(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    now = datetime.now(timezone.utc).timestamp()
    record_model_cooldown("opencode/new-default", now + 60, settings_file=settings)
    record_model_cooldown("opencode/new-fallback", now + 60, settings_file=settings)
    record_model_cooldown("opencode/other", now + 60, settings_file=settings)

    update_model_settings(
        settings,
        default_model="opencode/new-default",
        fallback_models=["opencode/new-fallback"],
    )
    assert get_model_cooldown("opencode/new-default", settings) is None
    assert get_model_cooldown("opencode/new-fallback", settings) is None
    assert get_model_cooldown("opencode/other", settings) is not None

    reset_model_settings(settings)
    assert get_model_cooldown("opencode/other", settings) is None


def test_stale_lock_is_removed(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    path = cooldowns_file_for_settings(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    lock.write_text("stale", encoding="utf-8")
    stale = time.time() - 11
    import os
    os.utime(lock, (stale, stale))

    entry = record_model_cooldown("opencode/a", datetime.now(timezone.utc).timestamp() + 30, settings_file=settings)
    assert entry.model == "opencode/a"


def test_strict_cooldown_classifier() -> None:
    now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)

    assert is_cooldown_worthy_error("HTTP 429 Too Many Requests", now=now) == (True, False)
    assert is_cooldown_worthy_error("Out of tokens", now=now) == (True, True)
    assert is_cooldown_worthy_error("quota exceeded; retry-after 30 seconds", now=now) == (True, True)
    assert is_cooldown_worthy_error("HTTP 429", headers={"Retry-After": "60"}, now=now) == (True, False)

    negatives = (
        "Model unavailable",
        "provider daemon stopped",
        "request timed out",
        "process interrupted",
        "operation aborted",
        "generic model error",
        "provider could not start",
    )
    for text in negatives:
        assert is_cooldown_worthy_error(text, now=now) == (False, False), text


def test_estimated_ttl_caps_are_source_specific(tmp_path: Path) -> None:
    settings = tmp_path / "ttl.json"
    now = datetime.now(timezone.utc).timestamp()

    estimated_rate = record_model_cooldown(
        "opencode/rate", now + 1000, settings_file=settings,
        is_quota=False, source="estimated",
    )
    estimated_quota = record_model_cooldown(
        "opencode/quota", now + 1000, settings_file=settings,
        is_quota=True, source="estimated",
    )
    provider = record_model_cooldown(
        "opencode/provider", now + 1000, settings_file=settings,
        is_quota=True, source="provider",
    )

    now_after = datetime.now(timezone.utc).timestamp()
    assert estimated_rate.retry_at_epoch <= now_after + MAX_ESTIMATED_RATE_LIMIT_COOLDOWN_S
    assert estimated_quota.retry_at_epoch <= now_after + MAX_ESTIMATED_QUOTA_COOLDOWN_S
    assert provider.retry_at_epoch <= now_after + MAX_PROVIDER_COOLDOWN_S


def test_manage_and_server_status_expose_cooldown_readiness(tmp_path: Path) -> None:
    import asyncio

    from agy_opencode_mcp.config import ServerConfig
    from agy_opencode_mcp.daemon.credentials import EphemeralCredentials
    from agy_opencode_mcp.daemon.manager import DaemonManager
    from agy_opencode_mcp.settings import update_model_settings
    from agy_opencode_mcp.tools.delegation.service import DelegationService

    settings = tmp_path / "settings.json"
    update_model_settings(settings, default_model="opencode/default", fallback_models=["opencode/fallback"])
    now = datetime.now(timezone.utc).timestamp()
    record_model_cooldown("opencode/default", now + 60, settings_file=settings, reason="429")

    cfg = ServerConfig.from_env(tmp_path)
    cfg = __import__("dataclasses").replace(cfg, settings_file=settings)
    credentials = EphemeralCredentials()
    credentials.set_password("pw")
    daemon = DaemonManager(cfg, credentials)
    from agy_opencode_mcp.daemon.http_client import OpenCodeClient
    service = DelegationService(cfg, daemon, OpenCodeClient(daemon))

    model_status = service.manage_model_settings("get")
    assert model_status.active_cooldowns
    assert model_status.next_available_model == {"provider": "opencode", "id": "fallback"}
    assert model_status.all_models_on_cooldown is False

    status = asyncio.run(service.server_control("status", session_disabled=True))
    assert status.active_cooldowns
    assert status.next_available_model == {"provider": "opencode", "id": "fallback"}
    assert status.all_models_on_cooldown is False


def test_cooldown_preflight_enriched_summary_and_active_default(tmp_path: Path) -> None:
    from dataclasses import replace

    from agy_opencode_mcp.config import ServerConfig
    from agy_opencode_mcp.contract.models import ModelSpec
    from agy_opencode_mcp.contract.validate import ValidatedDiscoverOrder, LimitsSpec
    from agy_opencode_mcp.daemon.credentials import EphemeralCredentials
    from agy_opencode_mcp.daemon.http_client import OpenCodeClient
    from agy_opencode_mcp.daemon.manager import DaemonManager
    from agy_opencode_mcp.settings import update_model_settings
    from agy_opencode_mcp.tools.delegation.service import DelegationService

    settings = tmp_path / "preflight.json"
    update_model_settings(settings, default_model="opencode/default", fallback_models=[])
    now = datetime.now(timezone.utc).timestamp()
    record_model_cooldown("opencode/default", now + 75, settings_file=settings)

    cfg = replace(ServerConfig.from_env(tmp_path), settings_file=settings)
    creds = EphemeralCredentials()
    creds.set_password("pw")
    daemon = DaemonManager(cfg, creds)
    service = DelegationService(cfg, daemon, OpenCodeClient(daemon))
    order = ValidatedDiscoverOrder(
        repo_root=tmp_path,
        objective="x" * 20,
        session_id=None,
        read_only=("README.md",),
        model=ModelSpec(provider="opencode", id="default"),
        limits=LimitsSpec(),
        canonical_root=tmp_path,
        common_dir=tmp_path,
        explicit_model=False,
    )

    blocked, summary = service._cooldown_preflight(order)
    assert blocked
    assert summary is not None
    assert "human" not in summary.lower() or "remaining" in summary.lower()
    assert "Earliest retry window" in summary
    assert "Active default model remains unchanged" in summary
    assert "/opencode-models" in summary
    assert "opencode_list_models" in summary


def test_explicit_override_bypasses_preflight_and_can_clear(tmp_path: Path) -> None:
    from dataclasses import replace

    from agy_opencode_mcp.config import ServerConfig
    from agy_opencode_mcp.contract.models import ModelSpec
    from agy_opencode_mcp.contract.validate import ValidatedDiscoverOrder, LimitsSpec
    from agy_opencode_mcp.daemon.credentials import EphemeralCredentials
    from agy_opencode_mcp.daemon.http_client import OpenCodeClient
    from agy_opencode_mcp.daemon.manager import DaemonManager
    from agy_opencode_mcp.settings import update_model_settings
    from agy_opencode_mcp.tools.delegation.service import DelegationService

    settings = tmp_path / "override.json"
    update_model_settings(settings, default_model="opencode/default", fallback_models=[])
    now = datetime.now(timezone.utc).timestamp()
    record_model_cooldown("opencode/override", now + 60, settings_file=settings)

    cfg = replace(ServerConfig.from_env(tmp_path), settings_file=settings)
    creds = EphemeralCredentials()
    creds.set_password("pw")
    daemon = DaemonManager(cfg, creds)
    service = DelegationService(cfg, daemon, OpenCodeClient(daemon))
    order = ValidatedDiscoverOrder(
        repo_root=tmp_path,
        objective="x" * 20,
        session_id=None,
        read_only=("README.md",),
        model=ModelSpec(provider="opencode", id="override"),
        limits=LimitsSpec(),
        canonical_root=tmp_path,
        common_dir=tmp_path,
        explicit_model=True,
    )

    blocked, summary = service._cooldown_preflight(order)
    assert not blocked
    assert summary is None

