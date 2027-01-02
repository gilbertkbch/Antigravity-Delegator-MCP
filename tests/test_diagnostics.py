"""Tests for offline/live diagnostics, sanitized diagnostic bundles, and log tails."""

from __future__ import annotations

import json
import subprocess
import zipfile
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import agy_opencode_mcp.diagnostics as diag
from agy_opencode_mcp import __version__, cli, server, state
from agy_opencode_mcp.config import ServerConfig
from agy_opencode_mcp.logging_setup import DAEMON_LOG_FILENAME, SERVER_LOG_FILENAME
from agy_opencode_mcp.state import OwnerManifest, write_owner_manifest

_ENV_KEYS = (
    "OPENCODE_BIN",
    "OPENCODE_PORT",
    "OPENCODE_HOSTNAME",
    "OPENCODE_AUTO_SERVE",
    "OPENCODE_DEFAULT_PROVIDER",
    "OPENCODE_DEFAULT_MODEL",
    "DELEGATION_PID_DIR",
    "DELEGATION_STATE_FILE",
    "DELEGATION_DELEGATOR_STATE_FILE",
    "OPENCODE_DELEGATOR_STATE_FILE",
    "DELEGATION_RUNTIME_DIR",
    "DELEGATION_MAX_DAEMONS",
    "DELEGATION_DAEMON_IDLE_TTL_S",
    "DELEGATION_MAX_CONCURRENT_WORKERS",
    "DELEGATION_UPDATE_CACHE_FILE",
    "DELEGATION_SETTINGS_FILE",
    "DELEGATION_MANAGED_OPENCODE_DIR",
    "DELEGATION_LOG_DIR",
    "DELEGATION_LOG_LEVEL",
    "DELEGATION_LOG_MAX_BYTES",
    "DELEGATION_LOG_BACKUP_COUNT",
    "DELEGATION_LOG_MAX_TOTAL_BYTES",
    "DELEGATION_ARCHIVE_MAX_TOTAL_BYTES",
    "DELEGATION_ARCHIVE_MAX_AGE_DAYS",
    "DELEGATION_ARCHIVE_MAX_TOOL_OUTPUT_CHARS",
    "DELEGATION_MAX_OUTPUT_CHARS",
    "DELEGATION_MAX_OUTPUT_CHARS_CEILING",
    "DELEGATION_WALL_CLOCK_S",
    "DELEGATION_WALL_CLOCK_S_CEILING",
    "DELEGATION_ARCHIVE_DIR",
    "DELEGATION_WORKER_SHELL",
    "DELEGATION_GOVERNOR_ENABLED",
    "DELEGATION_SOFT_DEADLINE_FRACTION",
    "DELEGATION_WRAPUP_RESERVE_S",
    "DELEGATION_VERIFY_ALLOW_SHELL",
    "DELEGATION_VERIFY_ALLOWED_COMMANDS",
    "DELEGATION_VERIFY_ENV_PASSTHROUGH",
    "DELEGATION_AUTO_APPROVE",
    "DELEGATION_MCP_GITHUB_REPO",
    "DELEGATION_OPENCODE_REGISTRY_URL",
    "DELEGATION_SUPPORTED_OPENCODE_VERSION",
    "DELEGATION_AUTO_CHECK_UPDATES",
    "DELEGATION_UPDATE_CHECK_INTERVAL_S",
)


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ServerConfig:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DELEGATION_SETTINGS_FILE", str(tmp_path / "settings.json"))
    base = ServerConfig.from_env(default_directory=tmp_path)
    return replace(
        base,
        state_file=tmp_path / "state.json",
        settings_file=tmp_path / "settings.json",
        runtime_dir=tmp_path / "runtime",
        log_dir=tmp_path / "logs",
        managed_opencode_dir=tmp_path / "managed",
        archive_dir=".agents",
        log_max_total_bytes=0,
        archive_max_total_bytes=0,
    )


def _fake_which(name: str) -> str:
    return f"/fake/bin/{name}"


def _doctor(cfg: ServerConfig, tmp_path: Path, **overrides: Any) -> diag.DoctorReport:
    options: dict[str, Any] = {
        "directory": tmp_path,
        "which": _fake_which,
        "git_version_probe": lambda: "git version 2.40.1",
        "opencode_detector": lambda **kwargs: None,
        "opencode_version_probe": lambda path: None,
        "pid_alive": lambda pid: True,
    }
    options.update(overrides)
    return diag.run_doctor(cfg, **options)


def _check(report: diag.DoctorReport, name: str) -> diag.DiagnosticCheck:
    for check in report.checks:
        if check.name == name:
            return check
    raise AssertionError(f"check {name!r} not found in {[c.name for c in report.checks]}")


def _write_plugin_bundle(
    plugin_dir: Path,
    skill_dir: Path,
    *,
    version: str = __version__,
) -> None:
    (plugin_dir / "rules").mkdir(parents=True, exist_ok=True)
    (plugin_dir / "skills" / "opencode-delegator-off").mkdir(
        parents=True, exist_ok=True
    )
    (plugin_dir / "skills" / "opencode-models").mkdir(parents=True, exist_ok=True)
    (plugin_dir / "skills" / "opencode-delegation-rules").mkdir(
        parents=True, exist_ok=True
    )
    (plugin_dir / "agents").mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": diag.MCP_SERVER_NAME, "version": version}),
        encoding="utf-8",
    )
    (plugin_dir / "rules" / "AGENTS.md").write_text("rules\n", encoding="utf-8")
    (plugin_dir / "skills" / "opencode-delegator-off" / "SKILL.md").write_text(
        "off\n", encoding="utf-8"
    )
    (plugin_dir / "skills" / "opencode-models" / "SKILL.md").write_text(
        "models\n", encoding="utf-8"
    )
    (plugin_dir / "skills" / "opencode-delegation-rules" / "SKILL.md").write_text(
        "rules\n", encoding="utf-8"
    )
    (plugin_dir / "agents" / "opencode-worker.md").write_text(
        "worker\n", encoding="utf-8"
    )
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("skill\n", encoding="utf-8")


def _write_mcp_config(
    path: Path,
    command: str,
    *,
    env: dict[str, Any] | None = None,
    timeout: Any = 3600,
    legacy: bool = False,
    extra_servers: dict[str, Any] | None = None,
    add_timeout: bool = True,
) -> None:
    servers: dict[str, Any] = dict(extra_servers or {})
    entry: dict[str, Any] = {
        "command": command,
        "args": [],
        "env": dict(env or {}),
    }
    if add_timeout:
        entry["timeoutSeconds"] = timeout
    servers[diag.MCP_SERVER_NAME] = entry
    if legacy:
        servers[diag.LEGACY_MCP_SERVER_NAME] = {"command": "old"}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"theme": "dark", "mcpServers": servers}),
        encoding="utf-8",
    )


def _git_init(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    return path


def _write_file(path: Path, text: str = "data\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_default_paths_and_constants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    assert diag.MCP_SERVER_NAME == "antigravity-delegation-mcp"
    assert diag.LEGACY_MCP_SERVER_NAME == "agy-opencode-delegation"
    assert diag.default_mcp_config_path() == (
        fake_home / ".gemini" / "config" / "mcp_config.json"
    )
    assert diag.default_plugin_dir() == (
        fake_home / ".gemini" / "config" / "plugins" / "antigravity-delegation-mcp"
    )
    assert diag.default_skill_dir() == (
        fake_home / ".gemini" / "config" / "skills" / "antigravity-delegation-mcp"
    )


def test_report_semantics_and_to_dict() -> None:
    pass_check = diag.DiagnosticCheck(name="a", status="pass", summary="ok")
    warn_check = diag.DiagnosticCheck(
        name="b", status="warn", summary="careful", detail={"x": 1}, remediation="fix"
    )
    fail_check = diag.DiagnosticCheck(name="c", status="fail", summary="broken")
    ok_report = diag.DoctorReport(
        checked_at="2026-01-01T00:00:00+00:00",
        ok=True,
        checks=(pass_check, warn_check),
        platform_info={"system": "test"},
    )
    assert ok_report.ok is True
    payload = ok_report.to_dict()
    assert payload["checked_at"] == "2026-01-01T00:00:00+00:00"
    assert [c["status"] for c in payload["checks"]] == ["pass", "warn"]
    assert payload["checks"][1]["detail"] == {"x": 1}
    assert payload["checks"][1]["remediation"] == "fix"
    assert pass_check.to_dict()["remediation"] is None
    assert pass_check.to_dict()["detail"] == {}
    failed_report = diag.DoctorReport(
        checked_at="2026-01-01T00:00:00+00:00",
        ok=False,
        checks=(pass_check, fail_check),
        platform_info={},
    )
    assert failed_report.ok is False


def test_offline_check_order_and_live_skip(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    report = _doctor(cfg, tmp_path)
    assert [c.name for c in report.checks] == [
        "python_runtime",
        "git_environment",
        "mcp_config",
        "plugin_and_skill",
        "state_and_settings",
        "opencode_binary",
        "runtime_hygiene",
        "logs_and_archives",
        "live_opencode_probe",
    ]
    live = _check(report, "live_opencode_probe")
    assert live.status == "skip"
    assert report.ok is False
    assert isinstance(report.checked_at, str)
    assert "+00:00" in report.checked_at
    datetime.fromisoformat(report.checked_at)


def test_python_runtime_pass_and_fail(cfg: ServerConfig, tmp_path: Path) -> None:
    report = _doctor(cfg, tmp_path, python_version=(3, 12, 1))
    check = _check(report, "python_runtime")
    assert check.status == "pass"
    assert check.detail["version"] == "3.12.1"
    assert check.detail["__version__"] == __version__
    assert check.detail["package_version"] == __version__
    assert check.detail["executable"]
    assert check.detail["install_mode"] in {"managed_venv", "editable", "tool_env"}

    old = _doctor(cfg, tmp_path, python_version=(3, 10, 9))
    old_check = _check(old, "python_runtime")
    assert old_check.status == "fail"
    assert old.ok is False
    assert "3.11" in (old_check.remediation or "")
    assert old_check.detail["version"] == "3.10.9"


def test_git_environment_missing_old_and_pass(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    missing = _doctor(cfg, tmp_path, which=lambda name: None)
    missing_check = _check(missing, "git_environment")
    assert missing_check.status == "fail"
    assert missing_check.detail["git_path"] is None

    old = _doctor(
        cfg,
        tmp_path,
        git_version_probe=lambda: "git version 2.30.2",
    )
    old_check = _check(old, "git_environment")
    assert old_check.status == "warn"
    assert old_check.detail["version"] == "2.30.2"
    assert old_check.detail["fallback_mode"] is True
    assert old_check.remediation

    current = _doctor(cfg, tmp_path)
    current_check = _check(current, "git_environment")
    assert current_check.status == "pass"
    assert current_check.detail["version"] == "2.40.1"
    assert current_check.detail["fallback_mode"] is False


def test_git_environment_repo_gitignore_warning_and_clear(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    repo = _git_init(tmp_path / "repo")
    report = _doctor(cfg, tmp_path, directory=repo)
    check = _check(report, "git_environment")
    assert check.status == "warn"
    assert check.detail["work_tree"] == str(repo.resolve())
    assert ".agents/opencode/" in check.detail["not_ignored"]
    assert ".agents/discovery/" in check.detail["not_ignored"]
    assert ".gitignore" in (check.remediation or "")

    (repo / ".gitignore").write_text(
        ".agents/opencode/\n.agents/discovery/\n", encoding="utf-8"
    )
    cleared = _doctor(cfg, tmp_path, directory=repo)
    cleared_check = _check(cleared, "git_environment")
    assert cleared_check.status == "pass"
    assert all(cleared_check.detail["ignore_checks"].values())


def test_mcp_config_missing_invalid_and_entry_failures(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    path = tmp_path / "mcp_config.json"
    missing = _doctor(cfg, tmp_path, mcp_config_path=path)
    assert _check(missing, "mcp_config").status == "fail"

    path.write_text("not json", encoding="utf-8")
    invalid = _doctor(cfg, tmp_path, mcp_config_path=path)
    invalid_check = _check(invalid, "mcp_config")
    assert invalid_check.status == "fail"
    assert "invalid JSON" in invalid_check.summary or "invalid" in invalid_check.summary.lower()

    path.write_text(json.dumps({"mcpServers": {"other": {}}}), encoding="utf-8")
    no_entry = _doctor(cfg, tmp_path, mcp_config_path=path)
    assert _check(no_entry, "mcp_config").status == "fail"

    _write_mcp_config(path, str(tmp_path / "does-not-exist.exe"))
    missing_cmd = _doctor(cfg, tmp_path, mcp_config_path=path)
    assert _check(missing_cmd, "mcp_config").status == "fail"

    _write_mcp_config(path, "agy-opencode-mcp", timeout=0)
    bad_timeout = _doctor(cfg, tmp_path, mcp_config_path=path)
    timeout_check = _check(bad_timeout, "mcp_config")
    assert timeout_check.status == "fail"
    assert "timeoutSeconds" in timeout_check.summary

    _write_mcp_config(path, "agy-opencode-mcp", timeout="3600")
    bad_timeout_type = _doctor(cfg, tmp_path, mcp_config_path=path)
    assert _check(bad_timeout_type, "mcp_config").status == "fail"


def test_mcp_config_pass_warn_suspicious_and_legacy(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    path = tmp_path / "mcp_config.json"
    _write_mcp_config(path, "agy-opencode-mcp", timeout=-1)
    original = path.read_text(encoding="utf-8")
    report = _doctor(cfg, tmp_path, mcp_config_path=path)
    check = _check(report, "mcp_config")
    assert check.status == "pass"
    assert check.detail["timeout_seconds"] == -1
    assert path.read_text(encoding="utf-8") == original

    _write_mcp_config(path, "agy-opencode-mcp")
    _write_mcp_config(path, "agy-opencode-mcp", legacy=True)
    legacy_report = _doctor(cfg, tmp_path, mcp_config_path=path)
    legacy_check = _check(legacy_report, "mcp_config")
    assert legacy_check.status == "warn"
    assert legacy_check.detail["legacy_present"] is True
    assert "legacy" in legacy_check.summary
    assert "agy-opencode-delegation" in (legacy_check.remediation or "")

    tool = _write_file(tmp_path / "Downloads" / "agy-opencode-mcp.exe")
    _write_mcp_config(path, str(tool))
    suspicious_report = _doctor(cfg, tmp_path, mcp_config_path=path)
    suspicious_check = _check(suspicious_report, "mcp_config")
    assert suspicious_check.status == "warn"
    assert suspicious_check.detail["suspicious_command_path"] is True
    assert "Downloads" in suspicious_check.summary or "Temp" in suspicious_check.summary


def test_plugin_and_skill_pass_missing_and_version_warn(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    plugin_dir = tmp_path / "plugin"
    skill_dir = tmp_path / "skill"
    _write_plugin_bundle(plugin_dir, skill_dir)
    report = _doctor(
        cfg,
        tmp_path,
        plugin_dir=plugin_dir,
        skill_dir=skill_dir,
    )
    check = _check(report, "plugin_and_skill")
    assert check.status == "pass"
    assert check.detail["plugin_version"] == __version__
    assert check.detail["missing"] == []

    missing_plugin = tmp_path / "missing-plugin"
    missing_skill = tmp_path / "missing-skill"
    missing_report = _doctor(
        cfg,
        tmp_path,
        plugin_dir=missing_plugin,
        skill_dir=missing_skill,
    )
    missing_check = _check(missing_report, "plugin_and_skill")
    assert missing_check.status == "fail"
    assert len(missing_check.detail["missing"]) == 7

    stale_plugin = tmp_path / "stale-plugin"
    stale_skill = tmp_path / "stale-skill"
    _write_plugin_bundle(stale_plugin, stale_skill, version="0.0.0")
    stale_report = _doctor(
        cfg,
        tmp_path,
        plugin_dir=stale_plugin,
        skill_dir=stale_skill,
    )
    stale_check = _check(stale_report, "plugin_and_skill")
    assert stale_check.status == "warn"
    assert stale_check.detail["plugin_version"] == "0.0.0"
    assert stale_check.remediation == "agy-opencode setup --force"


def test_state_and_settings_defaults_custom_and_corrupt(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    defaults = _doctor(cfg, tmp_path)
    default_check = _check(defaults, "state_and_settings")
    assert default_check.status == "pass"
    assert default_check.detail["delegator_enabled"] is True
    assert default_check.detail["default_model"] == "opencode/deepseek-v4.1-flash-free"
    assert default_check.detail["fallback_models"] == []
    assert not cfg.state_file.exists()
    assert not cfg.settings_file.exists()

    cfg.state_file.write_text(json.dumps({"enabled": False}), encoding="utf-8")
    cfg.settings_file.write_text(
        json.dumps(
            {
                "default_model": {"provider": "p", "id": "m"},
                "fallback_models": [
                    {"provider": "p", "id": "f1"},
                    "p/f2",
                ],
            }
        ),
        encoding="utf-8",
    )
    custom = _doctor(cfg, tmp_path)
    custom_check = _check(custom, "state_and_settings")
    assert custom_check.status == "pass"
    assert custom_check.detail["delegator_enabled"] is False
    assert custom_check.detail["default_model"] == "p/m"
    assert custom_check.detail["fallback_models"] == ["p/f1", "p/f2"]

    cfg.state_file.write_text("{broken", encoding="utf-8")
    cfg.settings_file.write_text("[broken", encoding="utf-8")
    corrupt = _doctor(cfg, tmp_path)
    corrupt_check = _check(corrupt, "state_and_settings")
    assert corrupt_check.status == "warn"
    assert len(corrupt_check.detail["corrupt_files"]) == 2
    assert corrupt_check.remediation


def test_opencode_binary_pass_warn_and_fail(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    binary = _write_file(tmp_path / "bin" / "opencode.exe", "bin")
    seen_kwargs: dict[str, Any] = {}

    def detector(**kwargs: Any) -> tuple[str, bool]:
        seen_kwargs.update(kwargs)
        return str(binary), False

    pass_report = _doctor(
        cfg,
        tmp_path,
        opencode_detector=detector,
        opencode_version_probe=lambda path: "2.7.0",
    )
    pass_check = _check(pass_report, "opencode_binary")
    assert pass_check.status == "pass"
    assert pass_check.detail["version"] == "2.7.0"
    assert pass_check.detail["binary_path"] == str(binary)
    assert seen_kwargs["configured"] == cfg.opencode_bin
    assert seen_kwargs["settings_file"] == cfg.settings_file
    assert seen_kwargs["managed_dir"] == cfg.managed_opencode_dir

    none_report = _doctor(cfg, tmp_path, opencode_detector=lambda **kw: None)
    assert _check(none_report, "opencode_binary").status == "fail"

    missing_report = _doctor(
        cfg,
        tmp_path,
        opencode_detector=lambda **kw: (str(tmp_path / "nope"), False),
    )
    assert _check(missing_report, "opencode_binary").status == "fail"

    no_version_report = _doctor(
        cfg,
        tmp_path,
        opencode_detector=lambda **kw: (str(binary), False),
        opencode_version_probe=lambda path: None,
    )
    assert _check(no_version_report, "opencode_binary").status == "fail"

    old_cfg = replace(cfg, supported_opencode_version="2.7.0")
    stale_report = _doctor(
        old_cfg,
        tmp_path,
        opencode_detector=lambda **kw: (str(binary), False),
        opencode_version_probe=lambda path: "2.6.0",
    )
    stale_check = _check(stale_report, "opencode_binary")
    assert stale_check.status == "warn"
    assert stale_check.remediation == "agy-opencode update"
    assert stale_check.detail["update_available"] is True


def test_runtime_hygiene_pass_warn_and_legacy_manifests(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    clean = _doctor(cfg, tmp_path)
    clean_check = _check(clean, "runtime_hygiene")
    assert clean_check.status == "pass"
    assert clean_check.detail["dead_owners"] == []

    write_owner_manifest(
        cfg.runtime_dir,
        OwnerManifest(mcp_pid=424242, started_at="2026-01-01T00:00:00+00:00"),
    )
    dead = _doctor(cfg, tmp_path, pid_alive=lambda pid: pid != 424242)
    dead_check = _check(dead, "runtime_hygiene")
    assert dead_check.status == "warn"
    assert len(dead_check.detail["dead_owners"]) == 1
    assert dead_check.detail["dead_owners"][0]["mcp_pid"] == 424242
    assert dead_check.remediation == "agy-opencode disable"

    alive = _doctor(cfg, tmp_path, pid_alive=lambda pid: True)
    assert _check(alive, "runtime_hygiene").status == "pass"

    legacy_dir = Path.home() / ".gemini" / "run" / "agy-opencode"
    write_owner_manifest(
        legacy_dir,
        OwnerManifest(mcp_pid=555555, started_at="2026-01-01T00:00:00+00:00"),
    )
    legacy_dead = _doctor(cfg, tmp_path, pid_alive=lambda pid: False)
    legacy_check = _check(legacy_dead, "runtime_hygiene")
    assert legacy_check.status == "warn"
    pids = {item["mcp_pid"] for item in legacy_check.detail["dead_owners"]}
    assert {424242, 555555} <= pids
    assert any(
        "agy-opencode" in item["runtime_dir"]
        for item in legacy_check.detail["dead_owners"]
    )


def test_runtime_hygiene_repo_leases_read_only(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    repo = _git_init(tmp_path / "repo")
    leases_path = repo / ".git" / "agy-opencode-leases.json"
    lease_payload = {
        "version": 1,
        "leases": [
            {
                "owner_id": "owner-1",
                "mcp_pid": 111,
                "paths": ["src/a.py"],
                "worktree_path": None,
                "acquired_at": 1.0,
                "heartbeat_at": 2.0,
            },
            {
                "owner_id": "stale-owner",
                "mcp_pid": 999,
                "paths": ["src/b.py"],
                "worktree_path": None,
                "acquired_at": 1.0,
                "heartbeat_at": 2.0,
            },
        ],
        "recent_releases": [],
    }
    before_text = json.dumps(lease_payload)
    leases_path.write_text(before_text, encoding="utf-8")
    report = _doctor(
        cfg,
        tmp_path,
        directory=repo,
        pid_alive=lambda pid: pid != 999,
    )
    check = _check(report, "runtime_hygiene")
    assert check.status == "pass"
    assert check.detail["lease_file_exists"] is True
    assert check.detail["active_lease_count"] == 1
    assert check.detail["active_leases"][0]["owner_id"] == "owner-1"
    assert check.detail["worktrees"] == []
    assert not (repo / ".git" / "agy-opencode-leases.lock").exists()
    assert leases_path.read_text(encoding="utf-8") == before_text


def test_logs_and_archives_absent_conflict_and_unwritable(
    cfg: ServerConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    absent = _doctor(cfg, tmp_path)
    absent_check = _check(absent, "logs_and_archives")
    assert absent_check.status == "pass"
    assert absent_check.detail["log_dir_exists"] is False
    assert absent_check.detail["parent_writable"] is True
    assert not cfg.log_dir.exists()

    conflict_cfg = replace(cfg, log_dir=tmp_path / "logs-file")
    conflict_cfg.log_dir.write_text("not a dir", encoding="utf-8")
    conflict = _doctor(conflict_cfg, tmp_path)
    conflict_check = _check(conflict, "logs_and_archives")
    assert conflict_check.status == "fail"

    monkeypatch.setattr(diag.os, "access", lambda path, mode: False)
    unwritable_cfg = replace(cfg, log_dir=tmp_path / "unwritable-logs")
    unwritable = _doctor(unwritable_cfg, tmp_path)
    unwritable_check = _check(unwritable, "logs_and_archives")
    assert unwritable_check.status == "fail"
    assert unwritable_check.detail["parent_writable"] is False
    assert not unwritable_cfg.log_dir.exists()


def test_logs_and_archives_caps_and_recent_errors(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    cap_cfg = replace(cfg, log_dir=tmp_path / "cap-logs", log_max_total_bytes=100)
    cap_cfg.log_dir.mkdir(parents=True, exist_ok=True)
    server_log = cap_cfg.log_dir / SERVER_LOG_FILENAME
    server_log.write_text(
        ("x" * 60)
        + "\n"
        + "2026-01-01 00:00:00,000 ERROR agy_opencode_mcp boom\n"
        + ("y" * 20)
        + "\n",
        encoding="utf-8",
    )
    (cap_cfg.log_dir / "server.log.1").write_text("z" * 10, encoding="utf-8")
    report = _doctor(cap_cfg, tmp_path)
    check = _check(report, "logs_and_archives")
    assert check.status == "warn"
    assert check.detail["log_file_count"] == 2
    assert check.detail["log_total_bytes"] >= 100
    assert check.detail["log_max_total_bytes"] == 100
    assert check.detail["recent_error_lines"] == 1
    assert "90%" in check.summary

    count_cfg = replace(cfg, log_dir=tmp_path / "count-logs", log_max_total_bytes=0)
    count_cfg.log_dir.mkdir(parents=True, exist_ok=True)
    lines = ["2026 ERROR early"] + ["2026 INFO filler"] * 1000 + [
        "2026 ERROR recent",
        "2026 ERROR recent2",
    ]
    (count_cfg.log_dir / SERVER_LOG_FILENAME).write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    count_report = _doctor(count_cfg, tmp_path)
    count_check = _check(count_report, "logs_and_archives")
    assert count_check.status == "pass"
    assert count_check.detail["recent_error_lines"] == 2


def test_logs_and_archives_archive_cap_and_stats(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    repo = _git_init(tmp_path / "repo")
    sessions = repo / ".agents" / "opencode" / "sessions"
    discovery = repo / ".agents" / "discovery"
    sessions.mkdir(parents=True, exist_ok=True)
    discovery.mkdir(parents=True, exist_ok=True)
    (sessions / "s1.md").write_text("a" * 60, encoding="utf-8")
    (discovery / "d1.md").write_text("b" * 60, encoding="utf-8")
    near_cap = replace(
        cfg,
        log_dir=tmp_path / "missing-logs",
        archive_max_total_bytes=100,
        archive_max_age_days=7,
    )
    report = _doctor(near_cap, tmp_path, directory=repo)
    check = _check(report, "logs_and_archives")
    assert check.status == "warn"
    assert check.detail["archive_file_count"] == 2
    assert check.detail["archive_total_bytes"] == 120
    assert check.detail["archive_max_total_bytes"] == 100
    assert check.detail["archive_max_age_days"] == 7
    assert check.detail["canonical_repo_root"] == str(repo.resolve())

    below_cap = replace(near_cap, archive_max_total_bytes=1000)
    ok_report = _doctor(below_cap, tmp_path, directory=repo)
    ok_check = _check(ok_report, "logs_and_archives")
    assert ok_check.status == "pass"
    assert ok_check.detail["archive_file_count"] == 2


class _StubDaemon:
    def __init__(
        self,
        config: ServerConfig,
        target: Path,
        *,
        fail: bool = False,
        stop_raises: bool = False,
    ) -> None:
        self.config = config
        self.target = target
        self.fail = fail
        self.stop_raises = stop_raises
        self.stopped = False
        self.ensure_called = False

    async def ensure_running(self, directory: Path | None = None, **kwargs: Any) -> Any:
        self.ensure_called = True
        if self.fail:
            raise RuntimeError("startup boom")
        return {"state": "ready", "port": 4321, "directory": str(directory)}

    async def stop(self) -> None:
        self.stopped = True
        if self.stop_raises:
            raise RuntimeError("stop failed")


class _StubClient:
    def __init__(self, info: Any, models: list[dict[str, Any]]) -> None:
        self.info = info
        self.models = models
        self.closed = False
        self.get_info_called = False

    async def get_info(self) -> dict[str, Any]:
        self.get_info_called = True
        return {"version": "2.7.0"}

    async def list_models(self) -> list[dict[str, Any]]:
        return list(self.models)

    async def close(self) -> None:
        self.closed = True


def _run_stub_live(
    cfg: ServerConfig,
    tmp_path: Path,
    *,
    models: list[dict[str, Any]],
    fail: bool = False,
    stop_raises: bool = False,
    directory: Path | None = None,
) -> tuple[diag.DoctorReport, dict[str, Any]]:
    captured: dict[str, Any] = {"daemons": [], "clients": []}

    def daemon_factory(config: ServerConfig, target: Path) -> _StubDaemon:
        daemon = _StubDaemon(
            config,
            target,
            fail=fail,
            stop_raises=stop_raises,
        )
        captured["daemons"].append(daemon)
        captured["target"] = target
        return daemon

    def client_factory(info: Any) -> _StubClient:
        client = _StubClient(info, models)
        captured["clients"].append(client)
        return client

    report = _doctor(
        cfg,
        tmp_path,
        directory=directory or tmp_path,
        live=True,
        daemon_factory=daemon_factory,
        client_factory=client_factory,
    )
    return report, captured


def test_live_probe_disabled_skips_factories(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    calls: list[Any] = []

    def factory(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        raise AssertionError("factory must not be called when live=False")

    report = _doctor(
        cfg,
        tmp_path,
        live=False,
        daemon_factory=factory,
        client_factory=factory,
    )
    live = _check(report, "live_opencode_probe")
    assert live.status == "skip"
    assert calls == []


def test_live_probe_injected_probe_and_exception(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    report = _doctor(
        cfg,
        tmp_path,
        live=True,
        live_probe=lambda: diag.DiagnosticCheck(
            name="live_opencode_probe",
            status="pass",
            summary="injected",
        ),
    )
    injected = _check(report, "live_opencode_probe")
    assert injected.status == "pass"
    assert injected.summary == "injected"

    seen: dict[str, Any] = {}

    def probe(**kwargs: Any) -> diag.DiagnosticCheck:
        seen.update(kwargs)
        return diag.DiagnosticCheck(
            name="live_opencode_probe", status="warn", summary="not advertised"
        )

    warn_report = _doctor(cfg, tmp_path, live=True, live_probe=probe)
    assert _check(warn_report, "live_opencode_probe").status == "warn"
    assert seen["config"] is cfg
    assert seen["directory"] == tmp_path

    def broken_probe() -> diag.DiagnosticCheck:
        raise RuntimeError("probe exploded")

    broken_report = _doctor(cfg, tmp_path, live=True, live_probe=broken_probe)
    broken_check = _check(broken_report, "live_opencode_probe")
    assert broken_check.status == "fail"
    assert "probe exploded" in broken_check.summary
    assert broken_report.ok is False


def test_live_probe_success_model_found(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    models = [
        {"providerID": cfg.default_provider, "modelID": cfg.default_model},
        {"providerID": "other", "modelID": "m2"},
    ]
    report, captured = _run_stub_live(cfg, tmp_path, models=models)
    check = _check(report, "live_opencode_probe")
    assert check.status == "pass"
    assert check.detail["model_found"] is True
    assert check.detail["model"] == f"{cfg.default_provider}/{cfg.default_model}"
    assert check.detail["model_count"] == 2
    assert check.detail["temp_dir_created"] is True
    assert check.detail["temp_dir_cleaned"] is True
    temp_dir = Path(check.detail["temp_dir"])
    assert not temp_dir.exists()
    daemon = captured["daemons"][0]
    client = captured["clients"][0]
    assert daemon.ensure_called is True
    assert daemon.stopped is True
    assert daemon.target == temp_dir
    assert client.closed is True
    assert client.get_info_called is True


def test_live_probe_warn_model_not_advertised(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    models = [{"providerID": "other", "modelID": "not-default"}]
    report, captured = _run_stub_live(cfg, tmp_path, models=models)
    check = _check(report, "live_opencode_probe")
    assert check.status == "warn"
    assert check.detail["model_found"] is False
    assert "other/not-default" in check.detail["available_models"]
    assert check.detail["temp_dir_cleaned"] is True
    assert not Path(check.detail["temp_dir"]).exists()
    assert captured["daemons"][0].stopped is True
    assert captured["clients"][0].closed is True


def test_live_probe_fail_on_startup_error_still_stops_and_cleans(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    report, captured = _run_stub_live(
        cfg, tmp_path, models=[], fail=True
    )
    check = _check(report, "live_opencode_probe")
    assert check.status == "fail"
    assert "startup boom" in check.summary
    assert check.detail["temp_dir_cleaned"] is True
    assert check.detail["temp_dir_created"] is True
    temp_dir = Path(check.detail["temp_dir"])
    assert not temp_dir.exists()
    daemon = captured["daemons"][0]
    assert daemon.ensure_called is True
    assert daemon.stopped is True
    assert captured["clients"] == []


def test_live_probe_stop_error_still_cleans_temp_and_repo_target(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    models = [
        {"providerID": cfg.default_provider, "modelID": cfg.default_model}
    ]
    report, captured = _run_stub_live(
        cfg, tmp_path, models=models, stop_raises=True
    )
    check = _check(report, "live_opencode_probe")
    assert check.detail["temp_dir_cleaned"] is True
    assert not Path(check.detail["temp_dir"]).exists()
    assert captured["daemons"][0].stopped is True
    assert "stop failed" in check.detail.get("stop_error", "")

    repo = _git_init(tmp_path / "repo")
    repo_report, repo_captured = _run_stub_live(
        cfg, tmp_path, models=models, directory=repo
    )
    repo_check = _check(repo_report, "live_opencode_probe")
    assert repo_check.status == "pass"
    assert repo_check.detail["temp_dir_created"] is False
    assert repo_check.detail["temp_dir_cleaned"] is True
    assert repo_check.detail["target_directory"] == str(repo.resolve())
    assert repo_captured["target"] == repo.resolve()
    assert repo.exists()
    assert repo_captured["daemons"][0].stopped is True
    assert repo_captured["clients"][0].closed is True


def test_export_bundle_redacts_strips_and_sanitizes(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    mcp_path = tmp_path / "mcp_config.json"
    _write_mcp_config(
        mcp_path,
        "agy-opencode-mcp",
        env={
            "OPENAI_API_KEY": "sk-openai-secret-value",
            "GITHUB_TOKEN": "ghp_1234567890abcdefghij",
            "MY_SECRET": "hidden-secret",
            "DB_PASS": "db-password",
            "AUTH_HEADER": "Bearer authsecretvalue",
            "DELEGATION_MAX_OUTPUT_CHARS": "10000",
            "OPENCODE_PORT": "0",
        },
        timeout=3600,
        legacy=True,
        extra_servers={
            "unrelated-server": {
                "command": "other",
                "env": {"OTHER_KEY": "leak-me"},
            }
        },
    )
    loaded = json.loads(mcp_path.read_text(encoding="utf-8"))
    loaded["otherTopLevel"] = "TOP_SECRET_MARKER"
    mcp_path.write_text(json.dumps(loaded), encoding="utf-8")

    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    (cfg.log_dir / SERVER_LOG_FILENAME).write_text(
        "\n".join(
            [
                "2026 INFO normal line",
                "Basic dXNlcjpwYXNz",
                "Bearer abc.def",
                "sk-abcdefghijklmnop",
                "OPENCODE_SERVER_PASSWORD=ephemeralpass123",
                "password=ephemeralpass123",
                '{"password": "ephemeralpass123"}',
                "server password ephemeralpass123",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (cfg.log_dir / DAEMON_LOG_FILENAME).write_text(
        "daemon Bearer daemon.token extra\n", encoding="utf-8"
    )
    cfg.settings_file.write_text(
        json.dumps(
            {
                "default_model": "opencode/x",
                "password": "settingspassword",
                "note": "Bearer settings.bearer",
            }
        ),
        encoding="utf-8",
    )
    cfg.state_file.write_text(
        json.dumps({"enabled": True, "password": "statepassword"}),
        encoding="utf-8",
    )
    write_owner_manifest(
        cfg.runtime_dir,
        OwnerManifest(mcp_pid=777, started_at="2026-01-01T00:00:00+00:00"),
    )
    report = diag.DoctorReport(
        checked_at="2026-01-01T00:00:00+00:00",
        ok=True,
        checks=(
            diag.DiagnosticCheck(
                name="leaky",
                status="warn",
                summary="Bearer report.token leak",
                detail={"url": "Basic cmVwb3J0OnRva2Vu"},
                remediation="sk-reportsecret123456",
            ),
        ),
        platform_info={"system": "test"},
    )
    output_path = tmp_path / "nested" / "bundle.zip"
    returned = diag.export_diagnostic_bundle(
        report,
        cfg,
        output_path,
        mcp_config_path=mcp_path,
        max_log_lines=50,
    )
    assert returned == output_path
    assert output_path.is_file()
    with zipfile.ZipFile(output_path) as archive:
        names = set(archive.namelist())
        assert {
            "doctor.json",
            "server.log.txt",
            "daemon.log.txt",
            "settings.json",
            "state.json",
            "mcp_config_entry.json",
            "manifests.json",
        } <= names

        entry_text = archive.read("mcp_config_entry.json").decode("utf-8")
        entry_payload = json.loads(entry_text)
        assert set(entry_payload.keys()) == {"mcpServers"}
        assert set(entry_payload["mcpServers"].keys()) == {diag.MCP_SERVER_NAME}
        env = entry_payload["mcpServers"][diag.MCP_SERVER_NAME]["env"]
        for secret_key in (
            "OPENAI_API_KEY",
            "GITHUB_TOKEN",
            "MY_SECRET",
            "DB_PASS",
            "AUTH_HEADER",
        ):
            assert env[secret_key] == "[REDACTED]"
        assert env["DELEGATION_MAX_OUTPUT_CHARS"] == "10000"
        assert env["OPENCODE_PORT"] == "0"
        for forbidden in (
            "unrelated-server",
            diag.LEGACY_MCP_SERVER_NAME,
            "TOP_SECRET_MARKER",
            "sk-openai-secret-value",
            "ghp_1234567890abcdefghij",
            "hidden-secret",
            "db-password",
            "authsecretvalue",
        ):
            assert forbidden not in entry_text

        server_text = archive.read("server.log.txt").decode("utf-8")
        assert "normal line" in server_text
        for secret in (
            "dXNlcjpwYXNz",
            "abc.def",
            "sk-abcdefghijklmnop",
            "ephemeralpass123",
        ):
            assert secret not in server_text
        assert "[REDACTED]" in server_text
        assert server_text.count("ephemeralpass123") == 0

        daemon_text = archive.read("daemon.log.txt").decode("utf-8")
        assert "daemon.token" not in daemon_text
        assert "Bearer [REDACTED]" in daemon_text

        settings_text = archive.read("settings.json").decode("utf-8")
        assert "settingspassword" not in settings_text
        assert "settings.bearer" not in settings_text
        assert "opencode/x" in settings_text
        state_text = archive.read("state.json").decode("utf-8")
        assert "statepassword" not in state_text
        assert '"enabled": true' in state_text

        doctor_text = archive.read("doctor.json").decode("utf-8")
        for secret in ("report.token", "cmVwb3J0OnRva2Vu", "sk-reportsecret123456"):
            assert secret not in doctor_text
        assert "Bearer [REDACTED]" in doctor_text

        manifests = json.loads(archive.read("manifests.json").decode("utf-8"))
        assert len(manifests) == 1
        assert manifests[0]["mcp_pid"] == 777
        assert manifests[0]["path"].endswith("mcp-777.json")


def test_export_bundle_optional_files_missing_and_log_line_cap(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    (cfg.log_dir / SERVER_LOG_FILENAME).write_text(
        "\n".join(f"line-{index}" for index in range(1, 21)) + "\n",
        encoding="utf-8",
    )
    report = diag.DoctorReport(
        checked_at="2026-01-01T00:00:00+00:00",
        ok=True,
        checks=(),
        platform_info={},
    )
    output_path = tmp_path / "bundle-missing.zip"
    returned = diag.export_diagnostic_bundle(
        report,
        cfg,
        output_path,
        mcp_config_path=tmp_path / "absent-mcp.json",
        max_log_lines=5,
    )
    assert returned == output_path
    with zipfile.ZipFile(output_path) as archive:
        names = set(archive.namelist())
        assert "settings.json" not in names
        assert "state.json" not in names
        server_lines = archive.read("server.log.txt").decode("utf-8").splitlines()
        assert server_lines == [
            "line-16",
            "line-17",
            "line-18",
            "line-19",
            "line-20",
        ]
        assert archive.read("daemon.log.txt").decode("utf-8") == ""
        entry_payload = json.loads(
            archive.read("mcp_config_entry.json").decode("utf-8")
        )
        assert entry_payload["mcpServers"] == {}
        assert "note" in entry_payload
        assert json.loads(archive.read("manifests.json").decode("utf-8")) == []


def test_read_log_tail_sources_validation_and_redaction(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    log_dir = tmp_path / "tail-logs"
    tail_cfg = replace(cfg, log_dir=log_dir)
    with pytest.raises(ValueError):
        diag.read_log_tail(tail_cfg, source="bogus")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        diag.read_log_tail(tail_cfg, tail=-1)

    empty = diag.read_log_tail(tail_cfg, source="all", tail=10)
    assert empty["log_dir"] == str(log_dir)
    assert empty["source"] == "all"
    assert empty["tail"] == 10
    assert set(empty["logs"].keys()) == {"server", "daemon"}
    assert empty["logs"]["server"]["exists"] is False
    assert empty["logs"]["server"]["size_bytes"] == 0
    assert empty["logs"]["server"]["lines"] == []

    log_dir.mkdir()
    server_log = log_dir / SERVER_LOG_FILENAME
    server_log.write_text(
        "first\nBasic dXNlcjpwYXNz\nthird\n", encoding="utf-8"
    )
    daemon_log = log_dir / DAEMON_LOG_FILENAME
    daemon_log.write_text("d1\nd2\n", encoding="utf-8")

    all_result = diag.read_log_tail(tail_cfg, source="all", tail=2)
    server_info = all_result["logs"]["server"]
    assert server_info["exists"] is True
    assert server_info["size_bytes"] == server_log.stat().st_size
    assert server_info["path"] == str(server_log)
    assert server_info["lines"] == ["Basic [REDACTED]", "third"]
    assert "dXNlcjpwYXNz" not in "\n".join(server_info["lines"])
    assert all_result["logs"]["daemon"]["lines"] == ["d1", "d2"]

    server_only = diag.read_log_tail(tail_cfg, source="server", tail=1)
    assert set(server_only["logs"].keys()) == {"server"}
    assert server_only["logs"]["server"]["lines"] == ["third"]

    daemon_only = diag.read_log_tail(tail_cfg, source="daemon", tail=2)
    assert set(daemon_only["logs"].keys()) == {"daemon"}
    assert daemon_only["logs"]["daemon"]["lines"] == ["d1", "d2"]

    zero_tail = diag.read_log_tail(tail_cfg, source="all", tail=0)
    assert zero_tail["logs"]["server"]["lines"] == []
    assert zero_tail["logs"]["daemon"]["lines"] == []


def test_format_report_text_and_all_pass_report(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    report = diag.DoctorReport(
        checked_at="2026-01-01T00:00:00+00:00",
        ok=True,
        checks=(
            diag.DiagnosticCheck(name="a", status="pass", summary="good"),
            diag.DiagnosticCheck(
                name="b",
                status="warn",
                summary="meh",
                remediation="do better",
            ),
            diag.DiagnosticCheck(name="c", status="skip", summary="skipped"),
        ),
        platform_info={},
    )
    text = diag.format_report_text(report)
    lines = text.splitlines()
    assert lines[0] == "[PASS] a: good"
    assert lines[1] == "[WARN] b: meh"
    assert lines[2] == "    -> do better"
    assert lines[3] == "[SKIP] c: skipped"
    assert lines[-1] == "Overall: OK"

    multi = diag.DoctorReport(
        checked_at="2026-01-01T00:00:00+00:00",
        ok=True,
        checks=(
            diag.DiagnosticCheck(
                name="m",
                status="warn",
                summary="multi",
                remediation="first line\nsecond line\n\nfourth line",
            ),
            diag.DiagnosticCheck(
                name="crlf",
                status="warn",
                summary="crlf",
                remediation="crlf first\r\ncrlf second\r\n\r\ncrlf fourth",
            ),
        ),
        platform_info={},
    )
    multi_text = diag.format_report_text(multi)
    assert "\r" not in multi_text
    multi_lines = multi_text.splitlines()
    assert multi_lines[0] == "[WARN] m: multi"
    assert multi_lines[1] == "    -> first line"
    assert multi_lines[2] == "       second line"
    assert multi_lines[3] == ""
    assert multi_lines[4] == "       fourth line"
    assert multi_lines[5] == "[WARN] crlf: crlf"
    assert multi_lines[6] == "    -> crlf first"
    assert multi_lines[7] == "       crlf second"
    assert multi_lines[8] == ""
    assert multi_lines[9] == "       crlf fourth"
    assert multi_lines[-1] == "Overall: OK"

    failed = diag.DoctorReport(
        checked_at="2026-01-01T00:00:00+00:00",
        ok=False,
        checks=(
            diag.DiagnosticCheck(name="x", status="fail", summary="nope"),
        ),
        platform_info={},
    )
    failed_text = diag.format_report_text(failed)
    assert "[FAIL] x: nope" in failed_text
    assert failed_text.splitlines()[-1] == "Overall: FAIL"

    mcp_path = tmp_path / "mcp_config.json"
    _write_mcp_config(mcp_path, "agy-opencode-mcp")
    plugin_dir = tmp_path / "plugin-full"
    skill_dir = tmp_path / "skill-full"
    _write_plugin_bundle(plugin_dir, skill_dir)
    binary = _write_file(tmp_path / "bin" / "opencode.exe", "bin")
    full = _doctor(
        cfg,
        tmp_path,
        directory=tmp_path,
        mcp_config_path=mcp_path,
        plugin_dir=plugin_dir,
        skill_dir=skill_dir,
        opencode_detector=lambda **kw: (str(binary), False),
        opencode_version_probe=lambda path: cfg.supported_opencode_version,
        python_version=(3, 12, 0),
    )
    assert full.ok is True
    assert all(
        check.status in {"pass", "skip"} for check in full.checks
    ), [(c.name, c.status, c.summary) for c in full.checks]
    assert diag.format_report_text(full).splitlines()[-1] == "Overall: OK"


def _doctor_cli_report(*, ok: bool) -> diag.DoctorReport:
    checks: tuple[diag.DiagnosticCheck, ...]
    if ok:
        checks = (
            diag.DiagnosticCheck(name="alpha", status="pass", summary="all good"),
            diag.DiagnosticCheck(
                name="beta",
                status="warn",
                summary="needs attention",
                remediation="run the fix",
            ),
        )
    else:
        checks = (
            diag.DiagnosticCheck(name="alpha", status="pass", summary="all good"),
            diag.DiagnosticCheck(name="gamma", status="fail", summary="broken"),
        )
    return diag.DoctorReport(
        checked_at="2026-01-01T00:00:00+00:00",
        ok=ok,
        checks=checks,
        platform_info={"system": "test"},
    )


def test_cli_doctor_exit_codes_and_json_and_bundle(
    cfg: ServerConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli.ServerConfig, "from_env", lambda *a, **k: cfg)
    calls: list[dict[str, Any]] = []
    state_report = {"report": _doctor_cli_report(ok=True)}

    def fake_run_doctor(
        config: ServerConfig, *, directory: Path | None = None, live: bool = False
    ) -> diag.DoctorReport:
        calls.append({"config": config, "directory": directory, "live": live})
        return state_report["report"]

    monkeypatch.setattr(cli, "run_doctor", fake_run_doctor)

    rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "[PASS] alpha: all good" in out
    assert "[WARN] beta: needs attention" in out
    assert "-> run the fix" in out
    assert "Overall: OK" in out
    assert calls[-1]["directory"] is None
    assert calls[-1]["live"] is False

    rc = cli.main(["doctor", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["command"] == "doctor"
    assert [check["name"] for check in payload["checks"]] == ["alpha", "beta"]

    state_report["report"] = _doctor_cli_report(ok=False)
    rc = cli.main(["doctor"])
    fail_out = capsys.readouterr().out
    assert rc == 1
    assert "[FAIL] gamma: broken" in fail_out
    assert "Overall: FAIL" in fail_out

    target_dir = tmp_path / "target"
    target_dir.mkdir()
    state_report["report"] = _doctor_cli_report(ok=True)
    rc = cli.main(
        ["doctor", "--directory", str(target_dir), "--live", "--bundle", str(tmp_path / "out.zip")]
    )
    bundle_out = capsys.readouterr().out
    bundle_file = tmp_path / "out.zip"
    assert rc == 0
    assert bundle_file.is_file()
    assert zipfile.is_zipfile(bundle_file)
    assert f"Bundle exported: {bundle_file}" in bundle_out
    assert calls[-1]["directory"] == target_dir
    assert calls[-1]["live"] is True

    json_bundle = tmp_path / "json-bundle.zip"
    rc = cli.main(["doctor", "--json", "--bundle", str(json_bundle)])
    json_payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert json_bundle.is_file()
    assert json_payload["bundle_path"] == str(json_bundle)
    assert json_payload["command"] == "doctor"


def test_cli_logs_source_tail_path_and_json(
    cfg: ServerConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    log_dir = tmp_path / "logs-test"
    log_cfg = replace(cfg, log_dir=log_dir)
    monkeypatch.setenv("DELEGATION_LOG_DIR", str(log_dir))
    monkeypatch.setattr(cli.ServerConfig, "from_env", lambda *a, **k: log_cfg)

    log_dir.mkdir(parents=True, exist_ok=True)
    server_log = log_dir / SERVER_LOG_FILENAME
    daemon_log = log_dir / DAEMON_LOG_FILENAME
    server_log.write_text("s1\ns2\ns3\ns4\n", encoding="utf-8")
    daemon_log.write_text("d1\nd2\nd3\n", encoding="utf-8")

    rc = cli.main(["logs"])
    text_out = capsys.readouterr().out
    assert rc == 0
    assert f"=== server ({server_log}) ===" in text_out
    assert f"=== daemon ({daemon_log}) ===" in text_out
    assert "s4" in text_out and "d3" in text_out

    rc = cli.main(["logs", "--source", "server", "--tail", "2", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["command"] == "logs"
    assert set(payload["logs"].keys()) == {"server"}
    assert payload["logs"]["server"]["lines"] == ["s3", "s4"]
    assert payload["tail"] == 2

    rc = cli.main(["logs", "--path"])
    path_out = capsys.readouterr().out.strip().splitlines()
    assert rc == 0
    assert path_out == [str(server_log), str(daemon_log)]

    rc = cli.main(["--json", "logs", "--path"])
    path_payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert path_payload["paths"] == {
        "server": str(server_log),
        "daemon": str(daemon_log),
    }

    rc = cli.main(["logs", "--tail", "-1"])
    err = capsys.readouterr()
    assert rc == 2
    assert "--tail" in err.err
    assert err.out == ""

    missing_cfg = replace(cfg, log_dir=tmp_path / "missing-logs")
    monkeypatch.setattr(cli.ServerConfig, "from_env", lambda *a, **k: missing_cfg)
    rc = cli.main(["logs", "--source", "server"])
    missing_out = capsys.readouterr().out
    assert rc == 0
    assert "=== server (" in missing_out
    assert "(missing)" in missing_out


def test_server_main_dispatches_doctor_and_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    return_code = {"rc": 0}

    def fake_cli_main(argv: Any) -> int:
        calls.append(list(argv))
        return return_code["rc"]

    monkeypatch.setattr(cli, "main", fake_cli_main)
    server.main(["doctor", "--json"])
    server.main(["logs", "--path"])
    assert calls == [["doctor", "--json"], ["logs", "--path"]]

    return_code["rc"] = 3
    with pytest.raises(SystemExit) as excinfo:
        server.main(["doctor", "--json"])
    assert excinfo.value.code == 3
    assert calls[-1] == ["doctor", "--json"]


def test_live_probe_passes_directory_to_client_methods(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    repo = _git_init(tmp_path / "repo").resolve()
    models = [
        {"providerID": cfg.default_provider, "modelID": cfg.default_model}
    ]

    class _DirRecordingClient:
        def __init__(self) -> None:
            self.get_info_directories: list[Any] = []
            self.list_models_directories: list[Any] = []
            self.closed = False

        async def get_info(self, directory: Path | None = None) -> dict[str, Any]:
            self.get_info_directories.append(directory)
            return {"version": "2.7.0"}

        async def list_models(self, directory: Path | None = None) -> list[dict[str, Any]]:
            self.list_models_directories.append(directory)
            return list(models)

        async def close(self) -> None:
            self.closed = True

    clients: list[_DirRecordingClient] = []
    targets: list[Path] = []

    def daemon_factory(config: ServerConfig, target: Path) -> _StubDaemon:
        targets.append(target)
        return _StubDaemon(config, target)

    def client_factory(info: Any) -> _DirRecordingClient:
        client = _DirRecordingClient()
        clients.append(client)
        return client

    report = _doctor(
        cfg,
        tmp_path,
        directory=repo,
        live=True,
        daemon_factory=daemon_factory,
        client_factory=client_factory,
    )
    check = _check(report, "live_opencode_probe")
    assert check.status == "pass"
    assert check.detail["target_directory"] == str(repo)
    assert targets == [repo]
    assert len(clients) == 1
    client = clients[0]
    assert client.get_info_directories == [repo]
    assert client.list_models_directories == [repo]
    assert client.closed is True


def test_effective_default_model_settings_and_env_precedence(
    cfg: ServerConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENCODE_DEFAULT_PROVIDER", "envprov")
    monkeypatch.setenv("OPENCODE_DEFAULT_MODEL", "envmodel")
    env_cfg = ServerConfig.from_env(default_directory=tmp_path)
    env_cfg = replace(
        env_cfg,
        state_file=cfg.state_file,
        settings_file=cfg.settings_file,
        runtime_dir=cfg.runtime_dir,
        log_dir=cfg.log_dir,
        managed_opencode_dir=cfg.managed_opencode_dir,
        archive_dir=".agents",
        log_max_total_bytes=0,
        archive_max_total_bytes=0,
    )
    assert env_cfg.default_provider == "envprov"
    assert env_cfg.default_model == "envmodel"

    report = _doctor(env_cfg, tmp_path)
    state_check = _check(report, "state_and_settings")
    assert state_check.status == "pass"
    assert state_check.detail["default_model"] == "envprov/envmodel"

    live_report, _ = _run_stub_live(
        env_cfg,
        tmp_path,
        models=[{"providerID": "envprov", "modelID": "envmodel"}],
    )
    live_check = _check(live_report, "live_opencode_probe")
    assert live_check.status == "pass"
    assert live_check.detail["model"] == "envprov/envmodel"

    env_cfg.settings_file.write_text(
        json.dumps(
            {"default_model": {"provider": "fileprov", "id": "filemodel"}}
        ),
        encoding="utf-8",
    )
    explicit_report = _doctor(env_cfg, tmp_path)
    explicit_check = _check(explicit_report, "state_and_settings")
    assert explicit_check.status == "pass"
    assert explicit_check.detail["default_model"] == "fileprov/filemodel"

    explicit_live, _ = _run_stub_live(
        env_cfg,
        tmp_path,
        models=[{"providerID": "fileprov", "modelID": "filemodel"}],
    )
    explicit_live_check = _check(explicit_live, "live_opencode_probe")
    assert explicit_live_check.status == "pass"
    assert explicit_live_check.detail["model"] == "fileprov/filemodel"


def test_redaction_prose_not_matched_and_secrets_redacted() -> None:
    prose = (
        "Basic auth enabled",
        "Bearer token missing",
        "Bearer header missing",
        "Bearer - optional",
        "Basic authentication required",
        "Basic configuration",
        "Basic credentials",
        "Bearer authorization failed",
        "Bearer authentication failed",
        "Bearer configuration missing",
        "Bearer credentials invalid",
        "Basic Authentication failed",
        "Basic AUTHORIZATION required",
        "Basic Configuration missing",
        "Basic Credentials invalid",
    )
    for text in prose:
        assert diag._redact(text) == text
        assert diag._sanitize(text) == text
    # Guard is token-delimiter bounded, not merely word-bounded: these redact.
    for text in (
        "Bearer authentication123",
        "Bearer authentication.secret",
        "Bearer credentials-token",
        "Basic configuration_secret",
        "Basic configuration+xyz",
    ):
        cleaned = diag._redact(text)
        assert "[REDACTED]" in cleaned
        assert text.split()[-1] not in cleaned

    redacted_cases = (
        "Basic c2VjcmV0OnBhc3M=",
        "Basic YWJjZDEyMzQ=",
        "Bearer eyJhbGciOiJIUzI1NiJ9.abc.def",
        "Bearer abc.def",
        "Bearer authsecretvalue",
        "Bearer daemon.token",
        "Bearer authentication123",
        "Bearer authentication.secret",
        "Bearer credentials-token",
        "Basic configuration_secret",
        "sk-abcdefghijklmnop",
    )
    for text in redacted_cases:
        cleaned = diag._redact(text)
        assert "[REDACTED]" in cleaned
        assert text.split()[-1] not in cleaned or "REDACTED" in cleaned
        assert diag._sanitize(text) == cleaned or "[REDACTED]" in diag._sanitize(text)
    assert diag._redact("Basic dXNlcjpwYXNz") == "Basic [REDACTED]"
    assert diag._redact("Bearer abc.def") == "Bearer [REDACTED]"
    assert diag._redact("Bearer authsecretvalue") == "Bearer [REDACTED]"
    assert diag._sanitize("sk-abcdefghijklmnop") == "[REDACTED]"

    secret_cases = (
        "OPENCODE_SERVER_PASSWORD=ephemeralpass123",
        "password=ephemeralpass123",
        '{"password": "ephemeralpass123"}',
        "server password ephemeralpass123",
    )
    for text in secret_cases:
        for cleaned in (diag._redact(text), diag._sanitize(text)):
            assert "ephemeralpass123" not in cleaned
            assert "[REDACTED]" in cleaned


def test_plugin_and_skill_missing_delegation_rules_skill(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    plugin_dir = tmp_path / "plugin-no-rules"
    skill_dir = tmp_path / "skill-no-rules"
    _write_plugin_bundle(plugin_dir, skill_dir)
    rules_skill = plugin_dir / "skills" / "opencode-delegation-rules" / "SKILL.md"
    rules_skill.unlink()
    report = _doctor(
        cfg,
        tmp_path,
        plugin_dir=plugin_dir,
        skill_dir=skill_dir,
    )
    check = _check(report, "plugin_and_skill")
    assert check.status == "fail"
    assert str(rules_skill) in check.detail["missing"]


def test_logs_and_archives_existing_unwritable_log_dir_fails(
    cfg: ServerConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_cfg = replace(cfg, log_dir=tmp_path / "existing-unwritable-logs")
    log_cfg.log_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(diag.os, "access", lambda path, mode: False)
    report = _doctor(log_cfg, tmp_path)
    check = _check(report, "logs_and_archives")
    assert check.status == "fail"
    assert check.detail["log_dir_writable"] is False
    assert "Fix permissions on the log directory" in (check.remediation or "")


def test_cli_doctor_bundle_export_oserror_text_and_json(
    cfg: ServerConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli.ServerConfig, "from_env", lambda *a, **k: cfg)
    monkeypatch.setattr(
        cli,
        "run_doctor",
        lambda *a, **k: _doctor_cli_report(ok=True),
    )

    def failing_export(*args: Any, **kwargs: Any) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr(cli, "export_diagnostic_bundle", failing_export)

    rc = cli.main(["doctor", "--bundle", str(tmp_path / "bad.zip")])
    captured = capsys.readouterr()
    assert rc == 1
    assert "Overall: OK" in captured.out
    assert "error: failed to export bundle: disk full" in captured.err
    assert "Bundle exported:" not in captured.out

    rc = cli.main(["doctor", "--json", "--bundle", str(tmp_path / "bad-json.zip")])
    json_captured = capsys.readouterr()
    assert rc == 1
    payload = json.loads(json_captured.out)
    assert payload["bundle_error"] == "disk full"
    assert "bundle_path" not in payload
    assert payload["command"] == "doctor"


def test_multi_warning_remediations_preserved(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    path = tmp_path / "mcp_config.json"
    tool = _write_file(tmp_path / "Downloads" / "agy-opencode-mcp.exe")
    _write_mcp_config(path, str(tool), legacy=True)
    mcp_report = _doctor(cfg, tmp_path, mcp_config_path=path)
    mcp_check = _check(mcp_report, "mcp_config")
    assert mcp_check.status == "warn"
    assert mcp_check.detail["suspicious_command_path"] is True
    assert mcp_check.detail["legacy_present"] is True
    mcp_remediation = mcp_check.remediation or ""
    assert "Move the MCP executable" in mcp_remediation
    assert "Remove the legacy" in mcp_remediation
    assert "agy-opencode-delegation" in mcp_remediation
    mcp_report_text = diag.format_report_text(mcp_report)
    assert "\r" not in mcp_report_text
    mcp_lines = mcp_report_text.splitlines()
    mcp_idx = next(
        i for i, line in enumerate(mcp_lines) if line.startswith("[WARN] mcp_config:")
    )
    assert mcp_lines[mcp_idx + 1].startswith("    -> Move the MCP executable")
    assert mcp_lines[mcp_idx + 2].startswith("       Remove the legacy")

    repo = _git_init(tmp_path / "repo-logs-archive")
    sessions = repo / ".agents" / "opencode" / "sessions"
    discovery = repo / ".agents" / "discovery"
    sessions.mkdir(parents=True, exist_ok=True)
    discovery.mkdir(parents=True, exist_ok=True)
    (sessions / "s1.md").write_text("a" * 60, encoding="utf-8")
    (discovery / "d1.md").write_text("b" * 60, encoding="utf-8")
    both_cfg = replace(
        cfg,
        log_dir=tmp_path / "both-cap-logs",
        log_max_total_bytes=100,
        archive_max_total_bytes=100,
    )
    both_cfg.log_dir.mkdir(parents=True, exist_ok=True)
    (both_cfg.log_dir / SERVER_LOG_FILENAME).write_text(
        "l" * 95, encoding="utf-8"
    )
    logs_report = _doctor(both_cfg, tmp_path, directory=repo)
    logs_check = _check(logs_report, "logs_and_archives")
    assert logs_check.status == "warn"
    logs_remediation = logs_check.remediation or ""
    assert "Logs are approaching" in logs_remediation
    assert "Archives are approaching" in logs_remediation

    git_report = _doctor(
        cfg,
        tmp_path,
        directory=repo,
        git_version_probe=lambda: "git version 2.30.2",
    )
    git_check = _check(git_report, "git_environment")
    assert git_check.status == "warn"
    assert git_check.detail["fallback_mode"] is True
    assert git_check.detail["not_ignored"]
    git_remediation = git_check.remediation or ""
    assert "Upgrade Git to 2.31" in git_remediation
    assert ".gitignore" in git_remediation
    git_report_text = diag.format_report_text(git_report)
    assert "\r" not in git_report_text
    git_lines = git_report_text.splitlines()
    git_idx = next(
        i for i, line in enumerate(git_lines) if line.startswith("[WARN] git_environment:")
    )
    assert git_lines[git_idx + 1].strip() == "-> Upgrade Git to 2.31 or newer for full worktree support."
    git_continuation_lines = [
        line for line in git_lines[git_idx + 1 :] if line.startswith("       ")
    ]
    assert any(".gitignore" in line for line in git_continuation_lines)
    assert any("Add these lines to .gitignore" in line for line in git_continuation_lines)


def test_default_pid_alive_fails_safe_on_probe_exception(
    cfg: ServerConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raising_pid_alive(pid: int) -> bool:
        raise RuntimeError("tasklist unavailable")

    monkeypatch.setattr(diag.state, "is_pid_alive", raising_pid_alive)
    assert diag._default_pid_alive(424242) is True

    write_owner_manifest(
        cfg.runtime_dir,
        OwnerManifest(mcp_pid=424242, started_at="2026-01-01T00:00:00+00:00"),
    )
    report = _doctor(cfg, tmp_path, pid_alive=diag._default_pid_alive)
    check = _check(report, "runtime_hygiene")
    assert check.status == "pass"
    assert check.detail["dead_owners"] == []


def test_absolute_external_archive_dir_and_missing_directory(
    cfg: ServerConfig, tmp_path: Path
) -> None:
    repo = _git_init(tmp_path / "repo-external-archive")
    external = tmp_path / "external-archive"
    sessions = external / "opencode" / "sessions"
    discovery = external / "discovery"
    sessions.mkdir(parents=True, exist_ok=True)
    discovery.mkdir(parents=True, exist_ok=True)
    (sessions / "s1.md").write_text("a" * 30, encoding="utf-8")
    (discovery / "d1.md").write_text("b" * 40, encoding="utf-8")
    external_cfg = replace(cfg, archive_dir=str(external))
    report = _doctor(external_cfg, tmp_path, directory=repo)

    logs_check = _check(report, "logs_and_archives")
    assert logs_check.detail["archive_file_count"] == 2
    assert logs_check.detail["archive_total_bytes"] == 70

    git_check = _check(report, "git_environment")
    assert git_check.detail["archive_dir_external"] is True
    assert git_check.detail["ignore_checks"] == {}
    assert git_check.detail["not_ignored"] == []
    assert git_check.status == "pass"

    missing_dir = tmp_path / "missing-target-dir"
    assert not missing_dir.exists()
    missing_report = _doctor(cfg, tmp_path, directory=missing_dir)
    missing_check = _check(missing_report, "git_environment")
    assert missing_check.status == "warn"
    assert missing_check.detail["directory_exists"] is False
    assert missing_check.detail["target_directory"] == str(missing_dir)
    assert "target directory does not exist" in missing_check.summary
    assert "Verify the --directory path exists" in (missing_check.remediation or "")


