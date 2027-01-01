"""Tests for the cross-platform installation helper."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("agy_setup", ROOT / "scripts" / "setup.py")
assert SPEC is not None and SPEC.loader is not None
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)


def test_platform_specific_entrypoints(tmp_path: Path) -> None:
    venv = tmp_path / ".venv"
    assert setup.venv_python_path(venv, "win32") == venv / "Scripts" / "python.exe"
    assert setup.venv_python_path(venv, "darwin") == venv / "bin" / "python"
    assert setup.entrypoint_path(venv, "win32") == venv / "Scripts" / "agy-opencode-mcp.exe"
    assert setup.entrypoint_path(venv, "darwin") == venv / "bin" / "agy-opencode-mcp"


def test_mcp_config_preserves_existing_settings_and_is_idempotent(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp_config.json"
    original = {
        "theme": "dark",
        "mcpServers": {"another-server": {"command": "other", "args": ["--safe"]}},
    }
    config_path.write_text(json.dumps(original), encoding="utf-8")
    executable = tmp_path / ".venv" / "bin" / "agy-opencode-mcp"

    setup.install_mcp_config(config_path, executable)
    configured = json.loads(config_path.read_text(encoding="utf-8"))

    assert configured["theme"] == "dark"
    assert configured["mcpServers"]["another-server"] == original["mcpServers"]["another-server"]
    entry = configured["mcpServers"][setup.SERVER_NAME]
    assert entry["command"] == str(executable.resolve())
    assert entry["env"] == setup.DEFAULT_ENV
    assert entry["timeoutSeconds"] == setup.DEFAULT_TIMEOUT_SECONDS
    assert len(list(tmp_path.glob("mcp_config.json.backup-*"))) == 1

    result = setup.install_mcp_config(config_path, executable)
    assert "already current" in result
    assert len(list(tmp_path.glob("mcp_config.json.backup-*"))) == 1


def test_mcp_config_conflict_requires_force_and_retains_backup(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp_config.json"
    original = {"mcpServers": {setup.SERVER_NAME: {"command": "old"}}}
    config_path.write_text(json.dumps(original), encoding="utf-8")
    executable = tmp_path / "new-executable"

    with pytest.raises(setup.SetupError, match="--force"):
        setup.install_mcp_config(config_path, executable)
    assert json.loads(config_path.read_text(encoding="utf-8")) == original

    setup.install_mcp_config(config_path, executable, force=True)
    assert json.loads(config_path.read_text(encoding="utf-8"))["mcpServers"][
        setup.SERVER_NAME
    ]["command"] == str(executable.resolve())
    backups = list(tmp_path.glob("mcp_config.json.backup-*"))
    assert len(backups) == 1
    assert json.loads(backups[0].read_text(encoding="utf-8")) == original


def test_mcp_config_force_migrates_legacy_server_registration(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp_config.json"
    original = {
        "theme": "dark",
        "mcpServers": {
            "another-server": {"command": "other", "args": []},
            setup.LEGACY_SERVER_NAMES[0]: {"command": "old-executable", "args": []},
        },
    }
    config_path.write_text(json.dumps(original), encoding="utf-8")
    executable = tmp_path / ".venv" / "bin" / "agy-opencode-mcp"

    setup.install_mcp_config(config_path, executable, force=True)
    configured = json.loads(config_path.read_text(encoding="utf-8"))

    assert configured["theme"] == "dark"
    assert configured["mcpServers"]["another-server"] == original["mcpServers"]["another-server"]
    assert setup.LEGACY_SERVER_NAMES[0] not in configured["mcpServers"]
    assert configured["mcpServers"][setup.SERVER_NAME]["command"] == str(executable.resolve())
    backups = list(tmp_path.glob("mcp_config.json.backup-*"))
    assert len(backups) == 1
    assert json.loads(backups[0].read_text(encoding="utf-8")) == original


def test_invalid_mcp_config_is_not_modified(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp_config.json"
    config_path.write_text("not json", encoding="utf-8")
    with pytest.raises(setup.SetupError, match="valid JSON"):
        setup.install_mcp_config(config_path, tmp_path / "server")
    assert config_path.read_text(encoding="utf-8") == "not json"


def test_nonexistent_mcp_config_creates_parent_dirs_and_file(tmp_path: Path) -> None:
    config_path = tmp_path / ".gemini" / "config" / "mcp_config.json"
    executable = tmp_path / ".venv" / "bin" / "agy-opencode-mcp"

    result = setup.install_mcp_config(config_path, executable)
    assert "Registered MCP server" in result
    assert config_path.is_file()
    configured = json.loads(config_path.read_text(encoding="utf-8"))
    assert configured["mcpServers"][setup.SERVER_NAME]["command"] == str(executable.resolve())
    assert not list(config_path.parent.glob("mcp_config.json.backup-*"))


@pytest.mark.parametrize("initial_content", ["", "   \n\t\n"])
def test_empty_mcp_config_is_populated_and_idempotent(
    tmp_path: Path, initial_content: str
) -> None:
    config_path = tmp_path / ".gemini" / "config" / "mcp_config.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(initial_content, encoding="utf-8")
    executable = tmp_path / ".venv" / "bin" / "agy-opencode-mcp"

    dry_result = setup.install_mcp_config(config_path, executable, dry_run=True)
    assert "Would add MCP registration" in dry_result
    assert config_path.read_text(encoding="utf-8") == initial_content

    result = setup.install_mcp_config(config_path, executable)
    assert "Registered MCP server" in result
    configured = json.loads(config_path.read_text(encoding="utf-8"))
    assert configured["mcpServers"][setup.SERVER_NAME]["command"] == str(executable.resolve())
    assert len(list(config_path.parent.glob("mcp_config.json.backup-*"))) == 1

    second_result = setup.install_mcp_config(config_path, executable)
    assert "already current" in second_result


def test_plugin_install_is_idempotent_and_backs_up_replacement(tmp_path: Path) -> None:
    destination = tmp_path / "plugin"
    setup.install_plugin(setup.PLUGIN_SOURCE, destination)
    installed_manifest = destination / "plugin.json"
    original = installed_manifest.read_bytes()
    assert installed_manifest.is_file()
    assert (destination / "rules" / "AGENTS.md").is_file()
    assert (destination / "skills" / "opencode-delegator-off" / "SKILL.md").is_file()
    assert (destination / "agents" / "opencode-worker.md").is_file()
    assert not (destination / "skills" / setup.PLUGIN_NAME).exists()

    result = setup.install_plugin(setup.PLUGIN_SOURCE, destination)
    assert "already current" in result
    assert not list(tmp_path.glob("plugin.backup-*"))

    installed_manifest.write_text("locally changed", encoding="utf-8")
    with pytest.raises(setup.SetupError, match="--force"):
        setup.install_plugin(setup.PLUGIN_SOURCE, destination)

    setup.install_plugin(setup.PLUGIN_SOURCE, destination, force=True)
    assert installed_manifest.read_bytes() == original
    backups = list(tmp_path.glob("plugin.backup-*"))
    assert len(backups) == 1
    assert (backups[0] / "plugin.json").read_text(encoding="utf-8") == "locally changed"


def test_skill_install_is_idempotent_and_backs_up_replacement(tmp_path: Path) -> None:
    destination = tmp_path / "skills" / setup.SKILL_NAME
    setup.install_skill(setup.SKILL_SOURCE, destination)
    installed_skill = destination / "SKILL.md"
    original = installed_skill.read_bytes()
    assert installed_skill.is_file()
    assert "opencode_server_control" in installed_skill.read_text(encoding="utf-8")

    result = setup.install_skill(setup.SKILL_SOURCE, destination)
    assert "already current" in result
    assert not list(destination.parent.glob(f"{setup.SKILL_NAME}.backup-*"))

    installed_skill.write_text("locally changed", encoding="utf-8")
    with pytest.raises(setup.SetupError, match="--force"):
        setup.install_skill(setup.SKILL_SOURCE, destination)

    setup.install_skill(setup.SKILL_SOURCE, destination, force=True)
    assert installed_skill.read_bytes() == original
    backups = list(destination.parent.glob(f"{setup.SKILL_NAME}.backup-*"))
    assert len(backups) == 1
    assert (backups[0] / "SKILL.md").read_text(encoding="utf-8") == "locally changed"


def test_dry_run_writes_neither_config_nor_plugin(tmp_path: Path) -> None:
    config_path = tmp_path / "nested" / "mcp_config.json"
    plugin_dir = tmp_path / "plugins" / setup.PLUGIN_NAME
    skill_dir = tmp_path / "skills" / setup.PLUGIN_NAME
    setup.install_mcp_config(config_path, tmp_path / "server", dry_run=True)
    setup.install_plugin(setup.PLUGIN_SOURCE, plugin_dir, dry_run=True)
    setup.install_skill(setup.SKILL_SOURCE, skill_dir, dry_run=True)
    assert not config_path.exists()
    assert not config_path.parent.exists()
    assert not plugin_dir.exists()
    assert not plugin_dir.parent.exists()
    assert not skill_dir.exists()
    assert not skill_dir.parent.exists()


def test_target_gitignore_update_is_scoped_and_idempotent(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    ignore_path = repo / ".gitignore"
    ignore_path.write_text("# Existing\n", encoding="utf-8")

    setup.update_target_gitignore(repo)
    content = ignore_path.read_text(encoding="utf-8")
    assert content.startswith("# Existing\n")
    # v0.4.0: setup no longer adds the legacy static `.opencode-serve.pid` entry.
    assert ".opencode-serve.pid" not in setup.IGNORE_ENTRIES
    assert ".opencode-serve.pid" not in content.splitlines()
    for entry in setup.IGNORE_ENTRIES:
        assert content.splitlines().count(entry) == 1

    result = setup.update_target_gitignore(repo)
    assert "already current" in result
    assert ignore_path.read_text(encoding="utf-8") == content


def test_target_gitignore_dry_run_and_non_repository(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    setup.update_target_gitignore(repo, dry_run=True)
    assert not (repo / ".gitignore").exists()

    ordinary_directory = tmp_path / "ordinary"
    ordinary_directory.mkdir()
    with pytest.raises(setup.SetupError, match="Invalid target repository"):
        setup.update_target_gitignore(ordinary_directory, dry_run=True)


def test_main_dry_run_uses_no_filesystem_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(setup, "ensure_git", lambda **kwargs: None)
    monkeypatch.setattr(
        setup,
        "prepare_venv",
        lambda **kwargs: tmp_path / ".venv" / "bin" / "agy-opencode-mcp",
    )
    config_path = tmp_path / "home" / "mcp_config.json"
    plugin_dir = tmp_path / "home" / "plugin"
    skill_dir = tmp_path / "home" / "skill"
    result = setup.main(
        [
            "--dry-run",
            "--config-path",
            str(config_path),
            "--plugin-dir",
            str(plugin_dir),
            "--skill-dir",
            str(skill_dir),
        ]
    )
    assert result == 0
    assert not (tmp_path / "home").exists()


def test_main_defaults_to_gemini_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "userhome"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(setup, "ensure_git", lambda **kwargs: None)
    monkeypatch.setattr(
        setup,
        "prepare_venv",
        lambda **kwargs: tmp_path / ".venv" / "bin" / "agy-opencode-mcp",
    )
    recorded: dict[str, Path] = {}

    def fake_install_mcp_config(
        config_path: Path,
        executable: Path,
        *,
        timeout_seconds: int = setup.DEFAULT_TIMEOUT_SECONDS,
        force: bool = False,
        dry_run: bool = False,
    ) -> str:
        recorded["config_path"] = config_path
        recorded["timeout_seconds"] = timeout_seconds  # type: ignore[assignment]
        return "dry-run"

    def fake_install_plugin(
        source: Path, destination: Path, *, force: bool = False, dry_run: bool = False
    ) -> str:
        recorded["plugin_dir"] = destination
        return "dry-run"

    def fake_install_skill(
        source: Path, destination: Path, *, force: bool = False, dry_run: bool = False
    ) -> str:
        recorded["skill_dir"] = destination
        return "dry-run"

    monkeypatch.setattr(setup, "install_mcp_config", fake_install_mcp_config)
    monkeypatch.setattr(setup, "install_plugin", fake_install_plugin)
    monkeypatch.setattr(setup, "install_skill", fake_install_skill)

    result = setup.main(["--dry-run"])
    assert result == 0
    assert recorded["config_path"] == fake_home / ".gemini" / "config" / "mcp_config.json"
    assert recorded["timeout_seconds"] == 3600
    assert recorded["plugin_dir"] == fake_home / ".gemini" / "config" / "plugins" / setup.PLUGIN_NAME
    assert recorded["skill_dir"] == fake_home / ".gemini" / "config" / "skills" / setup.PLUGIN_NAME


def test_incompatible_venv_requires_explicit_recreate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(setup, "REPO_ROOT", tmp_path)
    venv = tmp_path / ".venv"
    venv.mkdir()
    with pytest.raises(setup.SetupError, match="--recreate-venv"):
        setup.prepare_venv(dev=False, recreate=False, dry_run=True, editable=True)
    setup.prepare_venv(dev=False, recreate=True, dry_run=True, editable=True)
    assert venv.exists(), "dry-run must not remove the existing environment"


def test_prepare_venv_defaults_to_managed_runtime_venv_and_preserves_editable_dev_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(setup, "REPO_ROOT", tmp_path)

    managed_venv = fake_home / ".gemini" / "runtime" / "antigravity-delegation-mcp" / "venv"
    assert setup.prepare_venv(dev=False, recreate=False, dry_run=True) == setup.entrypoint_path(
        managed_venv
    )
    assert not managed_venv.exists()
    output = capsys.readouterr().out
    assert str(managed_venv) in output
    assert "non-editable (managed runtime) mode" in output

    assert setup.prepare_venv(dev=False, recreate=False, dry_run=True, editable=True) == (
        setup.entrypoint_path(tmp_path / ".venv")
    )
    assert setup.prepare_venv(dev=True, recreate=False, dry_run=True) == setup.entrypoint_path(
        tmp_path / ".venv"
    )

    parser = setup.build_parser()
    assert parser.parse_args(["--editable"]).editable is True
    custom_venv = tmp_path / "custom-venv"
    assert parser.parse_args(["--venv-dir", str(custom_venv)]).venv_dir == custom_venv


def test_plugin_install_retries_transient_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "plugins" / setup.PLUGIN_NAME
    original_rename = Path.rename
    attempts = 0

    def flaky_rename(self: Path, target: Path) -> Path:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise PermissionError(5, "Access is denied")
        return original_rename(self, target)

    monkeypatch.setattr(setup.time, "sleep", lambda _: None)
    monkeypatch.setattr(Path, "rename", flaky_rename)

    result = setup.install_plugin(setup.PLUGIN_SOURCE, destination)
    assert "Installed companion plugin" in result
    assert attempts == 3
    assert (destination / "plugin.json").is_file()
    assert not list(destination.parent.glob(f".{setup.PLUGIN_NAME}-*"))


def test_plugin_install_falls_back_to_copy_on_persistent_staging_rename_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "plugins" / setup.PLUGIN_NAME
    original_rename = Path.rename

    def blocked_staging_rename(self: Path, target: Path) -> Path:
        if target == destination:
            raise PermissionError(5, "Access is denied")
        return original_rename(self, target)

    monkeypatch.setattr(setup.time, "sleep", lambda _: None)
    monkeypatch.setattr(Path, "rename", blocked_staging_rename)

    result = setup.install_plugin(setup.PLUGIN_SOURCE, destination)
    assert "Installed companion plugin" in result
    assert (destination / "plugin.json").is_file()
    assert (destination / "rules" / "AGENTS.md").is_file()
    assert (destination / "skills" / "opencode-delegator-off" / "SKILL.md").is_file()
    assert not list(destination.parent.glob(f".{setup.PLUGIN_NAME}-*"))


def test_plugin_install_reports_backup_lock_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "plugins" / setup.PLUGIN_NAME
    setup.install_plugin(setup.PLUGIN_SOURCE, destination)
    (destination / "plugin.json").write_text("locally changed", encoding="utf-8")

    def blocked_backup_rename(self: Path, target: Path) -> Path:
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(setup.time, "sleep", lambda _: None)
    monkeypatch.setattr(Path, "rename", blocked_backup_rename)

    with pytest.raises(setup.SetupError, match="Could not back up existing plugin directory"):
        setup.install_plugin(setup.PLUGIN_SOURCE, destination, force=True)
    assert (destination / "plugin.json").read_text(encoding="utf-8") == "locally changed"


def test_timeout_seconds_cli_default_custom_and_no_timeout(tmp_path: Path) -> None:
    assert setup.DEFAULT_TIMEOUT_SECONDS == 3600
    parser = setup.build_parser()
    assert parser.parse_args([]).timeout_seconds == 3600
    assert parser.parse_args(["--timeout-seconds", "-1"]).timeout_seconds == -1
    assert parser.parse_args(["--timeout-seconds=-1"]).timeout_seconds == -1
    assert parser.parse_args(["--timeout-seconds", "1200"]).timeout_seconds == 1200

    for bad in ("0", "-2", "abc"):
        with pytest.raises(SystemExit):
            parser.parse_args(["--timeout-seconds", bad])

    config_path = tmp_path / "mcp_config.json"
    executable = tmp_path / ".venv" / "bin" / "agy-opencode-mcp"

    setup.install_mcp_config(config_path, executable, timeout_seconds=1200)
    assert json.loads(config_path.read_text(encoding="utf-8"))["mcpServers"][setup.SERVER_NAME][
        "timeoutSeconds"
    ] == 1200

    setup.install_mcp_config(config_path, executable, timeout_seconds=-1, force=True)
    assert json.loads(config_path.read_text(encoding="utf-8"))["mcpServers"][setup.SERVER_NAME][
        "timeoutSeconds"
    ] == -1

    with pytest.raises(setup.SetupError, match="timeout-seconds"):
        setup.install_mcp_config(config_path, executable, timeout_seconds=0, force=True)


# ---------------------------------------------------------------------------
# OpenCode supported-version reading and ensure_opencode branches
# ---------------------------------------------------------------------------


def _fake_runner(
    *,
    version_stdout: str = "opencode v2.6.7\n",
    version_returncode: int = 0,
    other_returncode: int = 0,
    other_stderr: str = "",
):
    calls: list[tuple[list[str], dict[str, object]]] = []

    def runner(cmd, **kwargs):
        calls.append((list(cmd), dict(kwargs)))
        if "--version" in cmd:
            return subprocess.CompletedProcess(
                cmd, version_returncode, stdout=version_stdout, stderr=""
            )
        return subprocess.CompletedProcess(
            cmd, other_returncode, stdout="", stderr=other_stderr
        )

    return runner, calls


def test_get_supported_opencode_version_reads_pyproject_and_normalizes(tmp_path: Path) -> None:
    assert setup.get_supported_opencode_version() == "2.7.0"

    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[tool.agy_opencode_mcp]\nsupported_opencode_version = "v2.7.1"\n',
        encoding="utf-8",
    )
    assert setup.get_supported_opencode_version(pyproject) == "2.7.1"

    pyproject.write_text(
        '[tool.agy_opencode_mcp]\nsupported_opencode_version = "V3.0.0"\n',
        encoding="utf-8",
    )
    assert setup.get_supported_opencode_version(pyproject) == "3.0.0"

    missing = tmp_path / "missing.toml"
    assert setup.get_supported_opencode_version(missing) == setup.DEFAULT_SUPPORTED_OPENCODE_VERSION

    pyproject.write_text("not valid toml = [", encoding="utf-8")
    assert setup.get_supported_opencode_version(pyproject) == setup.DEFAULT_SUPPORTED_OPENCODE_VERSION

    pyproject.write_text("[tool.agy_opencode_mcp]\n", encoding="utf-8")
    assert setup.get_supported_opencode_version(pyproject) == setup.DEFAULT_SUPPORTED_OPENCODE_VERSION


def test_ensure_opencode_skip_does_nothing() -> None:
    prompts: list[str] = []
    runner, calls = _fake_runner()
    result = setup.ensure_opencode(
        skip=True,
        prompt_fn=lambda message: prompts.append(message) or True,
        run_fn=runner,
    )
    assert "skip" in result.lower()
    assert prompts == []
    assert calls == []


def test_ensure_opencode_missing_binary_installs_managed_binary_and_stores_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(setup, "_detect_existing_opencode_for_setup", lambda **kw: None)
    managed_dir = tmp_path / "runtime" / "antigravity-delegation-mcp" / "opencode"
    settings_file = tmp_path / "antigravity-delegation-mcp-settings.json"
    installed_calls: list[tuple[str, Path]] = []

    def fake_installer(*, version: str, install_dir: Path) -> object:
        installed_calls.append((version, install_dir))
        bin_path = install_dir / "bin" / "opencode.exe"
        bin_path.parent.mkdir(parents=True, exist_ok=True)
        bin_path.write_bytes(b"fake-bin")
        return type("Info", (), {"binary_path": str(bin_path), "version": version})()

    result = setup.ensure_opencode(
        supported_version="2.6.7",
        managed_opencode_dir=managed_dir,
        settings_file=settings_file,
        install_managed_fn=fake_installer,
    )
    assert installed_calls == [("2.6.7", managed_dir)]
    assert "Installed managed OpenCode CLI v2.6.7" in result
    stored = json.loads(settings_file.read_text(encoding="utf-8"))
    assert stored["opencode_location"]["managed"] is True
    assert stored["opencode_location"]["version"] == "2.6.7"
    assert stored["opencode_location"]["path"].endswith("opencode.exe")


def test_ensure_opencode_missing_binary_dry_run_makes_no_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(setup, "_detect_existing_opencode_for_setup", lambda **kw: None)
    managed_dir = tmp_path / "runtime" / "antigravity-delegation-mcp" / "opencode"
    settings_file = tmp_path / "antigravity-delegation-mcp-settings.json"
    called: list[bool] = []
    preview = setup.ensure_opencode(
        supported_version="v2.8.0",
        dry_run=True,
        managed_opencode_dir=managed_dir,
        settings_file=settings_file,
        install_managed_fn=lambda **kw: called.append(True),
    )
    assert called == []
    assert not managed_dir.exists()
    assert not settings_file.exists()
    assert "Would install managed OpenCode v2.8.0" in preview


def test_ensure_opencode_missing_binary_install_failure_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(setup, "_detect_existing_opencode_for_setup", lambda **kw: None)
    managed_dir = tmp_path / "runtime" / "antigravity-delegation-mcp" / "opencode"
    settings_file = tmp_path / "antigravity-delegation-mcp-settings.json"

    def broken_installer(**kwargs: object) -> object:
        raise RuntimeError("network offline")

    result = setup.ensure_opencode(
        supported_version="2.6.7",
        managed_opencode_dir=managed_dir,
        settings_file=settings_file,
        install_managed_fn=broken_installer,
    )
    assert "failed" in result.lower()
    assert "network offline" in result
    assert not settings_file.exists()


def test_ensure_opencode_existing_binary_skips_managed_install_and_stores_location(
    tmp_path: Path,
) -> None:
    external_bin = tmp_path / "custom" / "opencode.exe"
    external_bin.parent.mkdir(parents=True)
    external_bin.write_bytes(b"external")
    settings_file = tmp_path / "antigravity-delegation-mcp-settings.json"
    managed_dir = tmp_path / "runtime" / "antigravity-delegation-mcp" / "opencode"
    managed_install_called: list[bool] = []
    runner, calls = _fake_runner(version_stdout="opencode v2.6.7\n")

    result = setup.ensure_opencode(
        supported_version="2.6.7",
        opencode_bin=str(external_bin),
        managed_opencode_dir=managed_dir,
        settings_file=settings_file,
        run_fn=runner,
        install_managed_fn=lambda **kw: managed_install_called.append(True),
    )
    assert managed_install_called == []
    assert not managed_dir.exists()
    assert len(calls) == 1
    assert "no action needed" in result.lower()
    stored = json.loads(settings_file.read_text(encoding="utf-8"))
    assert stored["opencode_location"]["managed"] is False
    assert stored["opencode_location"]["version"] == "2.6.7"
    assert Path(stored["opencode_location"]["path"]) == external_bin


@pytest.mark.parametrize("installed", ["2.6.7", "v2.6.7", "2.7.0", "3.0.0"])
def test_ensure_opencode_equal_or_newer_does_nothing(
    installed: str, tmp_path: Path
) -> None:
    prompts: list[str] = []
    runner, calls = _fake_runner(version_stdout=f"opencode v{installed.lstrip('v')}\n")
    result = setup.ensure_opencode(
        supported_version="2.6.7",
        opencode_bin="opencode",
        prompt_fn=lambda message: prompts.append(message) or True,
        run_fn=runner,
        settings_file=tmp_path / "antigravity-delegation-mcp-settings.json",
    )
    assert prompts == []
    assert [cmd for cmd, _ in calls] == [["opencode", "--version"]]
    assert all(kwargs["shell"] is False for _, kwargs in calls)
    assert "no action" in result.lower()


def test_ensure_opencode_older_declined_warns_with_manual_upgrade(tmp_path: Path) -> None:
    prompts: list[str] = []
    runner, calls = _fake_runner(version_stdout="opencode v2.5.0\n")
    result = setup.ensure_opencode(
        supported_version="2.6.7",
        opencode_bin="opencode",
        prompt_fn=lambda message: prompts.append(message) or False,
        run_fn=runner,
        settings_file=tmp_path / "antigravity-delegation-mcp-settings.json",
    )
    assert prompts
    assert "unsupported" in prompts[0].lower()
    assert "v2.6.7" in prompts[0]
    assert [cmd for cmd, _ in calls] == [["opencode", "--version"]]
    assert "opencode upgrade 2.6.7" in result
    assert "unsupported" in result.lower()


def test_ensure_opencode_older_approved_and_yes_run_upgrade(tmp_path: Path) -> None:
    prompts: list[str] = []
    runner, calls = _fake_runner(version_stdout="opencode v2.5.0\n")
    result = setup.ensure_opencode(
        supported_version="2.6.7",
        opencode_bin="opencode",
        prompt_fn=lambda message: prompts.append(message) or True,
        run_fn=runner,
        settings_file=tmp_path / "antigravity-delegation-mcp-settings.json",
    )
    assert prompts
    assert [cmd for cmd, _ in calls] == [
        ["opencode", "--version"],
        ["opencode", "upgrade", "2.6.7"],
    ]
    assert all(kwargs["shell"] is False for _, kwargs in calls)
    assert "Upgraded OpenCode" in result

    prompts.clear()
    runner, calls = _fake_runner(version_stdout="opencode v2.5.0\n")
    result = setup.ensure_opencode(
        supported_version="2.6.7",
        yes=True,
        opencode_bin="opencode",
        prompt_fn=lambda message: prompts.append(message) or False,
        run_fn=runner,
        settings_file=tmp_path / "antigravity-delegation-mcp-settings.json",
    )
    assert prompts == []
    assert calls[-1][0] == ["opencode", "upgrade", "2.6.7"]
    assert "Upgraded OpenCode" in result


def test_ensure_opencode_older_dry_run_and_noninteractive_skip_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts: list[str] = []
    runner, calls = _fake_runner(version_stdout="opencode v2.5.0\n")
    preview = setup.ensure_opencode(
        supported_version="2.6.7",
        opencode_bin="opencode",
        dry_run=True,
        prompt_fn=lambda message: prompts.append(message) or True,
        run_fn=runner,
        settings_file=tmp_path / "antigravity-delegation-mcp-settings.json",
    )
    assert prompts == []
    assert [cmd for cmd, _ in calls] == [["opencode", "--version"]]
    assert "Would upgrade" in preview
    assert "opencode upgrade 2.6.7" in preview
    assert "v2.6.7" in preview

    class _NonInteractiveStdin:
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr(setup.sys, "stdin", _NonInteractiveStdin())
    runner, calls = _fake_runner(version_stdout="opencode v2.5.0\n")
    result = setup.ensure_opencode(
        supported_version="2.6.7",
        opencode_bin="opencode",
        run_fn=runner,
        settings_file=tmp_path / "antigravity-delegation-mcp-settings.json",
    )
    assert [cmd for cmd, _ in calls] == [["opencode", "--version"]]
    assert "opencode upgrade 2.6.7" in result


def test_ensure_opencode_uses_dynamic_supported_version_and_prerelease_order(
    tmp_path: Path,
) -> None:
    prompts: list[str] = []
    runner, calls = _fake_runner(version_stdout="opencode v2.6.7-beta.1\n")
    result = setup.ensure_opencode(
        supported_version="v2.8.0",
        opencode_bin="opencode",
        prompt_fn=lambda message: prompts.append(message) or True,
        run_fn=runner,
        settings_file=tmp_path / "antigravity-delegation-mcp-settings.json",
    )
    assert prompts and "v2.8.0" in prompts[0]
    assert calls[-1][0] == ["opencode", "upgrade", "2.8.0"]
    assert "v2.8.0" in result


@pytest.mark.parametrize(
    ("stdout", "returncode"),
    [
        ("garbage output\n", 0),
        ("", 0),
        ("opencode v2.6.0\n", 1),
    ],
)
def test_ensure_opencode_detection_error_warns_reinstall_without_upgrade(
    stdout: str, returncode: int, tmp_path: Path
) -> None:
    prompts: list[str] = []
    runner, calls = _fake_runner(
        version_stdout=stdout, version_returncode=returncode
    )
    result = setup.ensure_opencode(
        supported_version="2.6.7",
        opencode_bin="opencode",
        prompt_fn=lambda message: prompts.append(message) or True,
        run_fn=runner,
        settings_file=tmp_path / "antigravity-delegation-mcp-settings.json",
    )
    assert prompts == []
    assert [cmd for cmd, _ in calls] == [["opencode", "--version"]]
    assert "error detecting" in result.lower()
    assert "reinstall" in result.lower()
    assert "v2.6.7" in result


def test_ensure_opencode_detection_exception_and_upgrade_failure_warn(
    tmp_path: Path,
) -> None:
    calls: list[list[str]] = []

    def raising_runner(cmd, **kwargs):
        calls.append(list(cmd))
        raise OSError("cannot execute")

    result = setup.ensure_opencode(
        supported_version="2.6.7",
        opencode_bin="opencode",
        run_fn=raising_runner,
        settings_file=tmp_path / "antigravity-delegation-mcp-settings.json",
    )
    assert calls == [["opencode", "--version"]]
    assert "error detecting" in result.lower()
    assert "reinstall" in result.lower()
    assert "v2.6.7" in result

    runner, calls = _fake_runner(
        version_stdout="opencode v2.5.0\n",
        other_returncode=1,
        other_stderr="upgrade failed",
    )
    result = setup.ensure_opencode(
        supported_version="2.6.7",
        yes=True,
        opencode_bin="opencode",
        run_fn=runner,
        settings_file=tmp_path / "antigravity-delegation-mcp-settings.json",
    )
    assert calls[-1][0] == ["opencode", "upgrade", "2.6.7"]
    assert "failed" in result.lower()
    assert "opencode upgrade 2.6.7" in result


def test_ensure_opencode_upgrade_failure_strips_ansi_spinner_and_keeps_tail_error(
    tmp_path: Path,
) -> None:
    spinner = "".join(
        f"\x1b[?25l\x1b[999D\x1b[J\x1b[35m• Upgrading... {i}\x1b[0m\r"
        for i in range(40)
    )
    long_prefix = "\n".join(f"fetching package {i} " + "z" * 20 for i in range(40))
    stderr = (
        spinner
        + "\n"
        + long_prefix
        + "\n\x1b[31mError: EPERM: operation not permitted\x1b[0m\n"
    )
    runner, calls = _fake_runner(
        version_stdout="opencode v2.5.0\n",
        other_returncode=1,
        other_stderr=stderr,
    )
    result = setup.ensure_opencode(
        supported_version="2.6.7",
        yes=True,
        opencode_bin="opencode",
        run_fn=runner,
        settings_file=tmp_path / "antigravity-delegation-mcp-settings.json",
    )
    assert calls[-1][0] == ["opencode", "upgrade", "2.6.7"]
    assert "failed" in result.lower()
    assert "Error: EPERM: operation not permitted" in result
    assert "\x1b" not in result
    assert "\r" not in result
    assert "Upgrading" not in result
    assert "…" in result
    assert "opencode upgrade 2.6.7" in result


def test_ensure_opencode_first_install_runs_patcher_hook_when_existing_detected(
    tmp_path: Path,
) -> None:
    existing = tmp_path / "opencode.exe"
    existing.write_bytes(b"bin")
    settings_file = tmp_path / "settings.json"
    patcher_calls: list[dict[str, object]] = []

    def fake_patcher(**kwargs: object) -> str:
        patcher_calls.append(kwargs)
        return "Patcher verified OpenCode."

    result = setup.ensure_opencode(
        supported_version="2.6.7",
        opencode_bin=str(existing),
        settings_file=settings_file,
        patcher_fn=fake_patcher,
        yes=True,
    )
    assert result == "Patcher verified OpenCode."
    assert len(patcher_calls) == 1
    assert patcher_calls[0]["opencode_bin"] == str(existing)
    assert patcher_calls[0]["supported_version"] == "2.6.7"


def test_main_wires_skip_opencode_and_yes_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parser = setup.build_parser()
    defaults = parser.parse_args([])
    assert defaults.skip_opencode is False
    assert defaults.yes is False
    flags = parser.parse_args(["--skip-opencode", "--yes"])
    assert flags.skip_opencode is True
    assert flags.yes is True

    monkeypatch.setattr(setup, "ensure_git", lambda **kwargs: None)
    monkeypatch.setattr(
        setup,
        "prepare_venv",
        lambda **kwargs: tmp_path / ".venv" / "bin" / "agy-opencode-mcp",
    )
    monkeypatch.setattr(setup, "install_mcp_config", lambda *a, **kw: "mcp")
    monkeypatch.setattr(setup, "install_plugin", lambda *a, **kw: "plugin")
    monkeypatch.setattr(setup, "install_skill", lambda *a, **kw: "skill")
    captured: dict[str, object] = {}

    def fake_ensure_opencode(**kwargs):
        captured.update(kwargs)
        return "opencode"

    monkeypatch.setattr(setup, "ensure_opencode", fake_ensure_opencode)
    result = setup.main(
        [
            "--dry-run",
            "--yes",
            "--skip-opencode",
            "--install-prerequisites",
            "--config-path",
            str(tmp_path / "config.json"),
            "--plugin-dir",
            str(tmp_path / "plugin"),
            "--skill-dir",
            str(tmp_path / "skill"),
            "--settings-file",
            str(tmp_path / "settings.json"),
            "--managed-opencode-dir",
            str(tmp_path / "managed-opencode"),
        ]
    )
    assert result == 0
    assert captured == {
        "install_prerequisites": True,
        "yes": True,
        "dry_run": True,
        "skip": True,
        "settings_file": tmp_path / "settings.json",
        "managed_opencode_dir": tmp_path / "managed-opencode",
    }

