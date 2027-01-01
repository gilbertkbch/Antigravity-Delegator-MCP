"""Tests for wheel-bundled assets and the decoupled setup/uninstall runtime."""

from __future__ import annotations

import importlib.util
import json
import sys
import tomllib
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from agy_opencode_mcp import cli, config, installer, server
from agy_opencode_mcp.patcher import updaters
from agy_opencode_mcp.patcher.interfaces import ComponentVersionStatus

ROOT = Path(__file__).resolve().parents[1]

ASSET_FILES = (
    "plugins/antigravity-delegation-mcp/plugin.json",
    "plugins/antigravity-delegation-mcp/agents/opencode-worker.md",
    "plugins/antigravity-delegation-mcp/rules/AGENTS.md",
    "plugins/antigravity-delegation-mcp/skills/opencode-delegation-rules/SKILL.md",
    "plugins/antigravity-delegation-mcp/skills/opencode-delegator-off/SKILL.md",
    "plugins/antigravity-delegation-mcp/skills/opencode-models/SKILL.md",
    "skills/antigravity-delegation-mcp/SKILL.md",
)


def _load_script(name: str) -> ModuleType:
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"decoupled_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


setup_script = _load_script("setup")
uninstall_script = _load_script("uninstall")


def _status() -> ComponentVersionStatus:
    return ComponentVersionStatus(
        component="mcp",
        installed_version="0.5.0",
        latest_version="0.5.1",
        update_available=True,
        source="release",
    )


def _make_stub_entrypoint(bin_dir: Path) -> tuple[Path, Path]:
    bin_dir.mkdir(parents=True, exist_ok=True)
    py_name = "python.exe" if sys.platform.startswith("win") else "python"
    ep_name = (
        "agy-opencode-mcp.exe"
        if sys.platform.startswith("win")
        else "agy-opencode-mcp"
    )
    stub_py = bin_dir / py_name
    stub_ep = bin_dir / ep_name
    stub_py.write_bytes(b"")
    stub_ep.write_bytes(b"")
    return stub_py, stub_ep


def test_bundled_assets_mirror_repo_sources_byte_for_byte() -> None:
    for relative in ASSET_FILES:
        source = ROOT / relative
        bundled = ROOT / "src" / "agy_opencode_mcp" / "assets" / relative
        assert source.is_file(), f"Missing repo source asset: {relative}"
        assert bundled.is_file(), f"Missing bundled asset: {relative}"
        assert bundled.read_bytes() == source.read_bytes(), f"Asset drift: {relative}"

    with installer.bundled_plugin_source() as plugin_src:
        assert (plugin_src / "plugin.json").read_bytes() == (
            ROOT / "plugins" / "antigravity-delegation-mcp" / "plugin.json"
        ).read_bytes()
        assert (
            plugin_src / "skills" / "opencode-delegator-off" / "SKILL.md"
        ).is_file()
        assert (plugin_src / "skills" / "opencode-models" / "SKILL.md").is_file()
        assert (plugin_src / "rules" / "AGENTS.md").is_file()
        assert (plugin_src / "agents" / "opencode-worker.md").is_file()

    with installer.bundled_skill_source() as skill_src:
        assert (skill_src / "SKILL.md").read_bytes() == (
            ROOT / "skills" / "antigravity-delegation-mcp" / "SKILL.md"
        ).read_bytes()


def test_pyproject_bundles_asset_package_data() -> None:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        data = tomllib.load(handle)
    patterns = data["tool"]["setuptools"]["package-data"]["agy_opencode_mcp"]
    assert any("assets/plugins/antigravity-delegation-mcp" in item for item in patterns)
    assert any("assets/skills/antigravity-delegation-mcp" in item for item in patterns)


def test_config_runtime_venv_dir_default_and_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("DELEGATION_RUNTIME_VENV_DIR", raising=False)

    expected_default = (
        fake_home / ".gemini" / "runtime" / "antigravity-delegation-mcp" / "venv"
    )
    assert config.default_runtime_venv_dir() == expected_default
    assert config.ServerConfig.from_env(tmp_path).runtime_venv_dir == expected_default

    override = tmp_path / "custom" / "venv"
    monkeypatch.setenv("DELEGATION_RUNTIME_VENV_DIR", str(override))
    assert config.default_runtime_venv_dir() == override
    assert config.ServerConfig.from_env(tmp_path).runtime_venv_dir == override


def test_setup_script_managed_venv_default_overrides_and_editable_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(setup_script, "REPO_ROOT", repo_root)
    monkeypatch.delenv("DELEGATION_RUNTIME_VENV_DIR", raising=False)

    default_venv = (
        fake_home / ".gemini" / "runtime" / "antigravity-delegation-mcp" / "venv"
    )
    assert setup_script.default_managed_venv_dir() == default_venv

    env_venv = tmp_path / "env-override" / "antigravity-delegation-mcp" / "venv"
    monkeypatch.setenv("DELEGATION_RUNTIME_VENV_DIR", str(env_venv))
    assert setup_script.default_managed_venv_dir() == env_venv
    monkeypatch.delenv("DELEGATION_RUNTIME_VENV_DIR", raising=False)

    commands: list[list[str]] = []

    def fake_run(command: list[str]) -> None:
        commands.append(list(command))
        if "-m" in command and "venv" in command:
            target = Path(command[-1])
            py = setup_script.venv_python_path(target)
            ep = setup_script.entrypoint_path(target)
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_bytes(b"")
            ep.write_bytes(b"")

    monkeypatch.setattr(setup_script, "_run", fake_run)
    monkeypatch.setattr(setup_script, "_venv_is_compatible", lambda _py: True)

    # Default install -> managed runtime venv, non-editable.
    ep_default = setup_script.prepare_venv(dev=False, recreate=False, dry_run=False)
    assert ep_default == setup_script.entrypoint_path(default_venv)
    pip_default = [cmd for cmd in commands if "pip" in cmd][-1]
    assert "-e" not in pip_default
    assert pip_default[-1] == str(repo_root)

    # Explicit --venv-dir override -> non-editable into requested path.
    custom_venv = tmp_path / "custom-venv"
    ep_custom = setup_script.prepare_venv(
        dev=False, recreate=False, dry_run=False, venv_dir=custom_venv
    )
    assert ep_custom == setup_script.entrypoint_path(custom_venv)
    pip_custom = [cmd for cmd in commands if "pip" in cmd][-1]
    assert "-e" not in pip_custom

    # --editable -> repo-local .venv in editable mode.
    ep_editable = setup_script.prepare_venv(
        dev=False, recreate=False, dry_run=False, editable=True
    )
    assert ep_editable == setup_script.entrypoint_path(repo_root / ".venv")
    pip_editable = [cmd for cmd in commands if "pip" in cmd][-1]
    assert "-e" in pip_editable
    assert pip_editable[-1] == str(repo_root)

    # --dev -> repo-local .venv in editable mode with [dev].
    ep_dev = setup_script.prepare_venv(dev=True, recreate=False, dry_run=False)
    assert ep_dev == setup_script.entrypoint_path(repo_root / ".venv")
    pip_dev = [cmd for cmd in commands if "pip" in cmd][-1]
    assert "-e" in pip_dev
    assert pip_dev[-1] == f"{repo_root}[dev]"

    parser = setup_script.build_parser()
    parsed = parser.parse_args(["--editable", "--venv-dir", str(custom_venv)])
    assert parsed.editable is True
    assert parsed.venv_dir == custom_venv


def test_uninstall_script_env_overrides_keep_logs_guards_and_external_opencode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    external_opencode = tmp_path / "user-bin" / "opencode.exe"
    external_opencode.parent.mkdir(parents=True)
    external_opencode.write_bytes(b"external-user-binary")
    user_cfg = fake_home / ".config" / "opencode" / "opencode.json"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text("{}", encoding="utf-8")

    runtime_root = tmp_path / "override-runtime" / "antigravity-delegation-mcp"
    env_venv = runtime_root / "venv"
    env_logs = runtime_root / "logs"
    env_venv.mkdir(parents=True)
    (env_venv / "marker.txt").write_text("venv", encoding="utf-8")
    env_logs.mkdir(parents=True)
    (env_logs / "server.log").write_text("log", encoding="utf-8")

    monkeypatch.setenv("DELEGATION_RUNTIME_VENV_DIR", str(env_venv))
    monkeypatch.setenv("DELEGATION_LOG_DIR", str(env_logs))

    with pytest.raises(uninstall_script.UninstallError, match="Refusing to remove"):
        uninstall_script.uninstall_managed_venv(tmp_path / "other" / "venv")
    with pytest.raises(uninstall_script.UninstallError, match="Refusing to remove"):
        uninstall_script.uninstall_log_dir(tmp_path / "other" / "logs")

    rc = uninstall_script.main(["--keep-logs"])
    assert rc == 0
    assert not env_venv.exists()
    assert env_logs.is_dir()
    assert external_opencode.read_bytes() == b"external-user-binary"
    assert user_cfg.is_file()

    rc = uninstall_script.main([])
    assert rc == 0
    assert not env_logs.exists()
    assert not runtime_root.exists()
    assert external_opencode.is_file()
    assert user_cfg.is_file()


def test_installer_run_setup_resolves_current_entrypoint_and_which_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    stub_py, stub_ep = _make_stub_entrypoint(tmp_path / "tool-venv" / "bin")
    monkeypatch.setattr(installer.sys, "executable", str(stub_py))
    assert installer.resolve_current_entrypoint() == stub_ep

    # When not next to sys.executable, fall back to shutil.which.
    isolated_py = tmp_path / "other-venv" / "bin" / stub_py.name
    isolated_py.parent.mkdir(parents=True)
    isolated_py.write_bytes(b"")
    monkeypatch.setattr(installer.sys, "executable", str(isolated_py))
    monkeypatch.setattr(
        installer.shutil,
        "which",
        lambda cmd: str(stub_ep) if cmd == "agy-opencode-mcp" else "git",
    )
    assert installer.resolve_current_entrypoint() == stub_ep

    config_path = tmp_path / "config" / "mcp_config.json"
    plugin_dir = tmp_path / "config" / "plugins" / installer.PLUGIN_NAME
    skill_dir = tmp_path / "config" / "skills" / installer.SKILL_NAME
    settings_file = tmp_path / "config" / "settings.json"
    managed_opencode = tmp_path / "runtime" / "antigravity-delegation-mcp" / "opencode"

    payload = installer.run_setup(
        force=True,
        skip_opencode=True,
        skip_model_setup=True,
        timeout_seconds=1234,
        config_path=config_path,
        plugin_dir=plugin_dir,
        skill_dir=skill_dir,
        settings_file=settings_file,
        managed_opencode_dir=managed_opencode,
    )

    assert payload["ok"] is True
    assert payload["dry_run"] is False
    assert payload["executable"] == str(stub_ep)
    assert payload["config_path"] == str(config_path)
    assert payload["plugin_dir"] == str(plugin_dir)
    assert payload["skill_dir"] == str(skill_dir)
    assert isinstance(payload["steps"], list) and payload["steps"]
    configured = json.loads(config_path.read_text(encoding="utf-8"))
    entry = configured["mcpServers"][installer.SERVER_NAME]
    assert entry["command"] == str(stub_ep.resolve())
    assert entry["timeoutSeconds"] == 1234
    assert (plugin_dir / "plugin.json").read_bytes() == (
        ROOT / "plugins" / "antigravity-delegation-mcp" / "plugin.json"
    ).read_bytes()
    assert (plugin_dir / "skills" / "opencode-models" / "SKILL.md").read_bytes() == (
        ROOT
        / "plugins"
        / "antigravity-delegation-mcp"
        / "skills"
        / "opencode-models"
        / "SKILL.md"
    ).read_bytes()
    assert (skill_dir / "SKILL.md").read_bytes() == (
        ROOT / "skills" / "antigravity-delegation-mcp" / "SKILL.md"
    ).read_bytes()


def test_installer_run_uninstall_skips_active_managed_venv_self_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    managed_root = fake_home / ".gemini" / "runtime" / "antigravity-delegation-mcp"
    managed_venv = managed_root / "venv"
    active_py, _ = _make_stub_entrypoint(managed_venv / "Scripts")
    managed_logs = managed_root / "logs"
    managed_logs.mkdir(parents=True)
    (managed_logs / "server.log").write_text("log", encoding="utf-8")

    monkeypatch.setattr(installer.sys, "executable", str(active_py))
    monkeypatch.setattr(installer.sys, "prefix", str(managed_venv))

    payload = installer.run_uninstall()
    assert payload["ok"] is True
    assert managed_venv.is_dir(), "active venv must not delete itself mid-process"
    assert not managed_logs.exists()
    assert any("Skipped removing active managed runtime venv" in step for step in payload["steps"])


def test_cli_setup_and_uninstall_roundtrip_text_json_and_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    stub_py, stub_ep = _make_stub_entrypoint(tmp_path / "pipx-venv" / "bin")
    monkeypatch.setattr(installer.sys, "executable", str(stub_py))
    monkeypatch.setattr(
        installer.shutil,
        "which",
        lambda cmd: "git" if cmd == "git" else None,
    )

    config_path = fake_home / ".gemini" / "config" / "mcp_config.json"
    plugin_dir = fake_home / ".gemini" / "config" / "plugins" / installer.PLUGIN_NAME
    skill_dir = fake_home / ".gemini" / "config" / "skills" / installer.SKILL_NAME
    managed_root = fake_home / ".gemini" / "runtime" / "antigravity-delegation-mcp"
    managed_logs = managed_root / "logs"
    managed_logs.mkdir(parents=True)
    (managed_logs / "server.log").write_text("entry", encoding="utf-8")

    # --dry-run (JSON) performs zero writes.
    rc = cli.main(
        ["setup", "--dry-run", "--skip-opencode", "--skip-model-setup", "--json"]
    )
    assert rc == 0
    dry_setup = json.loads(capsys.readouterr().out)
    assert dry_setup["ok"] is True
    assert dry_setup["dry_run"] is True
    assert dry_setup["executable"] == str(stub_ep)
    assert not config_path.exists()
    assert not plugin_dir.exists()
    assert not skill_dir.exists()

    # Real setup (text output).
    rc = cli.main(["setup", "--skip-opencode", "--skip-model-setup", "--force"])
    assert rc == 0
    out_text = capsys.readouterr().out
    assert "Setup complete." in out_text
    assert config_path.is_file()
    assert plugin_dir.is_dir()
    assert skill_dir.is_dir()

    # Uninstall --dry-run (JSON) preserves everything.
    rc = cli.main(["uninstall", "--dry-run", "--json"])
    assert rc == 0
    dry_uninstall = json.loads(capsys.readouterr().out)
    assert dry_uninstall["ok"] is True
    assert dry_uninstall["dry_run"] is True
    assert config_path.is_file()
    assert managed_logs.is_dir()

    # Real uninstall (text output).
    rc = cli.main(["uninstall"])
    assert rc == 0
    assert "Uninstall complete." in capsys.readouterr().out
    assert not plugin_dir.exists()
    assert not skill_dir.exists()
    assert not managed_logs.exists()


def test_server_main_dispatches_setup_and_uninstall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_cli_main(argv: list[str]) -> int:
        calls.append(list(argv))
        return 0

    monkeypatch.setattr(cli, "main", fake_cli_main)
    server.main(["setup", "--dry-run"])
    server.main(["uninstall", "--dry-run"])
    assert calls == [["setup", "--dry-run"], ["uninstall", "--dry-run"]]


def test_updater_force_default_editable_for_repo_venv_and_wheel_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "setup.py").write_text("# setup\n", encoding="utf-8")

    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        calls.append(list(command))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(updaters.subprocess, "run", fake_run)

    # Standard update (python outside repo/.venv) keeps exact ["--force"].
    standard_updater = updaters.McpUpdater(repo_root=repo, python_bin="python-test")
    std_result = standard_updater._run_setup(repo, _status(), "0.5.1", [], None)
    assert std_result.status == "updated"
    assert Path(calls[-1][1]).as_posix().endswith("scripts/setup.py")
    assert calls[-1][2:] == ["--force"]

    # Python inside repo/.venv appends "--editable".
    repo_venv_py = repo / ".venv" / "Scripts" / "python.exe"
    repo_venv_py.parent.mkdir(parents=True)
    repo_venv_py.write_bytes(b"")
    editable_updater = updaters.McpUpdater(repo_root=repo, python_bin=str(repo_venv_py))
    ed_result = editable_updater._run_setup(repo, _status(), "0.5.1", [], None)
    assert ed_result.status == "updated"
    assert calls[-1][2:] == ["--force", "--editable"]

    # Missing scripts/setup.py gives actionable pipx / uv tool guidance.
    wheel_root = tmp_path / "site-packages"
    wheel_root.mkdir()
    wheel_result = standard_updater._run_setup(wheel_root, _status(), "0.5.1", [], None)
    assert wheel_result.status == "failed"
    assert wheel_result.error is not None
    assert "pipx upgrade agy-opencode-delegation-mcp" in wheel_result.error
    assert "uv tool upgrade agy-opencode-delegation-mcp" in wheel_result.error
    assert "agy-opencode setup --force" in wheel_result.error


def test_updater_blocks_wheel_and_venv_lib_installs_without_download_or_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloads: list[str] = []

    def fail_download(url: str, dest: Path) -> Path:
        downloads.append(url)
        raise AssertionError(f"must not download for wheel install: {url}")

    site_packages = tmp_path / "venv" / "Lib" / "site-packages"
    site_packages.mkdir(parents=True)
    venv_lib = tmp_path / "venv2" / "Lib"
    (venv_lib / "site-packages").mkdir(parents=True)

    for root in (site_packages, venv_lib):
        updater = updaters.McpUpdater(repo_root=root, download_fn=fail_download)
        dry = updater.apply(_status(), dry_run=True)
        assert dry.status == "dry_run"
        assert dry.steps == ("dry_run", "wheel_install_external_upgrade")
        assert dry.restart_required is False

        real = updater.apply(_status(), dry_run=False)
        assert real.status == "failed"
        assert real.steps == ("wheel_install",)
        assert real.error is not None
        assert "pipx upgrade agy-opencode-delegation-mcp" in real.error
        assert "uv tool upgrade agy-opencode-delegation-mcp" in real.error
        assert "agy-opencode setup --force" in real.error

    assert downloads == []
    assert list(site_packages.iterdir()) == []
    assert [p.name for p in venv_lib.iterdir()] == ["site-packages"]

    # Implicit wheel detection via package_file inside site-packages/dist-packages.
    implicit_root = tmp_path / "implicit-root"
    implicit_root.mkdir()
    assert (
        updaters._is_wheel_install(
            implicit_root,
            explicit_repo_root=False,
            package_file=site_packages / "agy_opencode_mcp" / "patcher" / "updaters.py",
        )
        is True
    )
    assert (
        updaters._is_wheel_install(
            implicit_root,
            explicit_repo_root=True,
            package_file=site_packages / "agy_opencode_mcp" / "patcher" / "updaters.py",
        )
        is False
    )


def test_config_and_setup_default_log_dir_honor_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    custom_logs = tmp_path / "custom" / "logs"
    monkeypatch.setenv("DELEGATION_LOG_DIR", str(custom_logs))
    assert config.default_log_dir() == custom_logs
    assert config.ServerConfig.from_env(tmp_path).log_dir == custom_logs
    assert setup_script.default_log_dir() == custom_logs


def test_installer_honors_delegation_env_overrides_and_blocks_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_settings = tmp_path / "custom-settings.json"
    env_state = tmp_path / "custom-state.json"
    env_runtime = tmp_path / "custom-run"
    env_opencode = tmp_path / "antigravity-delegation-mcp" / "opencode"
    env_venv = tmp_path / "antigravity-delegation-mcp" / "venv"
    env_logs = tmp_path / "antigravity-delegation-mcp" / "logs"

    monkeypatch.setenv("DELEGATION_SETTINGS_FILE", str(env_settings))
    monkeypatch.setenv("DELEGATION_STATE_FILE", str(env_state))
    monkeypatch.setenv("DELEGATION_RUNTIME_DIR", str(env_runtime))
    monkeypatch.setenv("DELEGATION_MANAGED_OPENCODE_DIR", str(env_opencode))
    monkeypatch.setenv("DELEGATION_RUNTIME_VENV_DIR", str(env_venv))
    monkeypatch.setenv("DELEGATION_LOG_DIR", str(env_logs))

    assert installer.default_settings_file() == env_settings
    assert installer.default_state_file() == env_state
    assert installer.default_runtime_dir() == env_runtime
    assert installer.default_managed_opencode_dir() == env_opencode

    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    payload = installer.run_uninstall(dry_run=True)
    assert payload["settings_file"] == str(env_settings)
    assert payload["state_file"] == str(env_state)
    assert payload["runtime_dir"] == str(env_runtime)
    assert payload["managed_opencode_dir"] == str(env_opencode)
    assert payload["managed_venv_dir"] == str(env_venv)
    assert payload["log_dir"] == str(env_logs)

    for bad_path in (
        tmp_path / "antigravity-delegation-mcp" / "venv" / ".." / "other",
        tmp_path / "other" / ".." / "antigravity-delegation-mcp" / "venv",
    ):
        with pytest.raises(installer.UninstallError, match="Refusing to remove"):
            installer.uninstall_managed_venv(bad_path)
    for bad_path in (
        tmp_path / "antigravity-delegation-mcp" / "logs" / ".." / "other",
        tmp_path / "other" / ".." / "antigravity-delegation-mcp" / "logs",
    ):
        with pytest.raises(installer.UninstallError, match="Refusing to remove"):
            installer.uninstall_log_dir(bad_path)
    for bad_path in (
        tmp_path / "antigravity-delegation-mcp" / "opencode" / ".." / "other",
        tmp_path / "other" / ".." / "antigravity-delegation-mcp" / "opencode",
    ):
        with pytest.raises(installer.UninstallError, match="Refusing to remove"):
            installer.uninstall_managed_opencode(bad_path)


def test_archiver_non_git_lock_path_respects_custom_archive_dir(
    tmp_path: Path,
) -> None:
    from agy_opencode_mcp.session import archiver

    non_git_dir = tmp_path / "not-a-repo"
    non_git_dir.mkdir()
    lock_path = archiver._archive_lock_path(
        non_git_dir, "sess123", archive_dir=".custom-agents"
    )
    assert lock_path.parent == non_git_dir.resolve() / ".custom-agents" / ".locks"
    assert lock_path.name == "agy-opencode-archive-sess123.lock"
